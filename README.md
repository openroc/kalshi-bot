# kalshi15m-alerts

A small, fast **alert-only** bot for Kalshi's 15-minute metals markets
(`KXGOLD15M` and `KXSILVER15M`).

It watches the underlying metal price on **Pyth Network** (the same source
Kalshi settles these contracts against) and the live contract odds on the
**Kalshi API**, and sends you a Telegram message when one of three setups
triggers.

> **The bot never trades.** It has no order code path at all. The HTTP client
> physically refuses to call any Kalshi endpoint whose path contains
> `order`, `portfolio`, `cancel`, `fcm` or `create_batch`
> (`k15m/kalshi.py::_assert_read_only`). You never need to give it a Kalshi
> key that can trade, and if you do give it one, only read endpoints are
> ever touched.

---

## 1. What it does

| Setup | Condition (all configurable per asset) | Alert |
|---|---|---|
| **A - Dip Reversal** | price below the contract target **and** YES ask between 5¢ and 15¢ **and** 4–10 min left **and** the price bounced ≥ 0.1 % in the last 60 s **and** the price is within 0.25 % of the target **and** the bounce covers ≥ 50 % of that gap | Buy YES, TP +10¢ (held to expiry when no spike comes) |
| **B - Momentum Scalp** | underlying moved ≥ X % in 30–60 s **and** the odds moved < Y¢ (i.e. odds lag behind) **and** 5–12 min left **and** entry ≥ 12¢ **and** entry ≤ 40¢ | Buy YES/NO in the direction of the move, TP +10–15¢ |
| **C - Overreaction Fade** | ≥ 10 min left **and** price spiked ≥ 0.05 % past the target **and** YES ≥ 88¢ (or ≤ 12¢) | Buy the cheap side at ≤ 12¢ (NO side only by default) — **switched off in the shipped config** (see 4) |

**Why the dip setup is guarded:** without a spike the dip is held to expiry, so
it only pays when the settlement price is back at the target. A 0.13 % bounce
on a 0.5 % hole is
not a recovery — it fires the alert and then quietly loses. The three guards
(`min_entry_cents`, `max_gap_pct`, `min_bounce_vs_gap_ratio`) keep the setup
on shallow dips whose bounce actually closes the gap. All three default to
`0` (= no limit), so an old config keeps the old behaviour.

**Why the dip has a take profit:** on the recorded alerts the dip was the only
setup without an exit, and every dip that was held to the expiry lost. A dip
contract spikes for a
moment and then collapses back to ~0¢. The dip now takes a +10¢ profit during
the spike and only falls back to the expiry when no spike comes (see 4 and 7.3).

Optional **filters** (each on/off; when on, **all** of them must agree):

* **HTF trend** – 1H/4H EMA pair computed from the Pyth history
  (e.g. only allow Buy-YES dip alerts in an uptrend).
* **Gold/silver correlation** – the two metals must not disagree.
* **DXY direction** – a rising dollar usually pressures metals.

**Reliability:** one alert per setup per contract window (cooldown), plus a
per-asset cooldown, an hourly cap and a **per-window cap** (at most 2 alerts
per 15-minute window, see 4); two per-contract guards (one setup per contract
- off; an open exposure cap - 40c since 2026-12-17, see 4 and 7.10); a Telegram
health message when a feed
disconnects or goes stale — naming the cause (missing key, timeout, …) on both
sides (price feed *and* market feed), since either one stops every alert;
the message is sent once per outage and repeated every 6 h while it lasts
(`health.re_notify_s`);
trading-hours gating so you never get a false alert from a closed market.

**Exit reminder:** if a setup carries a stop level, the bot tells you when
the position lost too much. It reminds — it never closes anything, and the
bot never trades at all (see 4).

**Journal:** every alert is written to `logs/alerts.csv` with the odds at the
alert, at take-profit and at expiry, the settlement price and the outcome.

**Paper / replay mode:** run the identical decision logic against a recorded
feed file (or a synthetic demo session) with no network at all.

---

## 2. Requirements

* Python **3.11+** (tested on 3.12)
* A **Telegram bot token** and your numeric **chat id**
* A **Pyth API key** – free, see below
* *(optional)* A **Kalshi API key** – only needed for the WebSocket feed

### Getting a Pyth API key (required since 2026-07-31)

Pyth moved price data behind an API key. Register a free account at
**<https://app.pyth.com>**, create an API key and put it in `.env`:

```
PYTH_API_KEY=your_key_here
```

The bot resolves the feed ids and the exponent automatically from the public
symbols API. With a **free** key it uses the spot feeds
(`Metal.XAU/USD` → Lazer id `346`, exponent `-3`;
`Metal.XAG/USD` → Lazer id `345`, exponent `-5`).

#### Pyth feed entitlements (important)

Not every Pyth feed is readable with every key. The metal **index** feeds are
gated behind the `pyth-indices` entitlement group:

| Feed | Lazer id | Free key |
|---|---|---|
| `Metal.Index.GOLD/USD` | 3153 | ❌ `Not entitled … requires access to ["pyth-indices"]` |
| `Metal.Index.SILVER/USD` | 3154 | ❌ same |
| `Metal.XAU/USD` (spot gold) | 346 | ✅ works |
| `Metal.XAG/USD` (spot silver) | 345 | ✅ works |

`config.yaml` therefore ships with the **spot** feeds. Your key's own grant
list (shown on <https://app.pyth.com>) is the authoritative answer for what
you can read – check it before adding a new series. A typical free key
covers `Metal.XAU/USD`, `Metal.XAG/USD`, the `Crypto.*` pairs, `FX.*` and
`Equity.US.*`, but not the `Metal.Index.*` feeds.

The bot names the reason in its health message when a feed is refused, e.g.

```
GOLD 15M feed problem: Not entitled: feed 3153 (… requires access to
one of the following groups: ["pyth-indices"])
```

If your key does have the `pyth-indices` entitlement, switch the two blocks
back to the index feeds:

```yaml
gold:
  pyth:
    price_feed_id: "fa0f57505be633c026896e15afef2c7ce2cf8ff9a45349d1da737f4f01266b01"
    symbol: "Metal.Index.GOLD/USD"
silver:
  pyth:
    price_feed_id: "6afca47e1c79ecd0d2844327efb463478417a9d498dfb0915ce5e88ae6d952d3"
    symbol: "Metal.Index.SILVER/USD"
```

> **Trade-off:** Kalshi settles `KXGOLD15M`/`KXSILVER15M` against its own
> reference price. The spot feeds track the market closely but are not
> bit-identical to that reference, so a threshold that is calibrated on one
> may be slightly off on the other.

### Getting a Kalshi API key (optional)

* **REST market data works keyless** – the bot polls the active contract
  every 3 s and still works out of the box.
* The **WebSocket** (ticker + order book deltas, ~50 ms updates) requires
  `KALSHI_API_KEY_ID` + `KALSHI_PRIVATE_KEY` in `.env`. Create the key at
  kalshi.com → Settings → API Keys. The private key is one PEM string; keep
  the `\n` escapes in `.env` (see `.env.example`).

### If Kalshi is unreachable from your machine

Some networks cannot reach the Kalshi hosts at all – a mainland-China
connection is the common case: DNS for `external-api.kalshi.com` resolves to
a hijacked address and the TCP connection to port 443 is blackholed, so
every request dies with `TimeoutError()` or "connection refused". The bot
says so explicitly at startup:

```
Kalshi API unreachable from this host: connection timed out - this host
cannot reach Kalshi (blocked network? run the bot on a VPS outside
mainland China or set kalshi.proxy).
```

Two ways out:

1. **Run it on a VPS outside the mainland** (recommended – `deploy/setup_ubuntu.sh`).
2. **Use a local proxy** – put `KALSHI_PROXY=http://127.0.0.1:7890` in `.env`
   (or `kalshi.proxy:` in `config.yaml`). The proxy is used for the REST
   calls *and* the websocket.

#### Which proxy URL to use

The proxy value is a URL, and the **scheme decides how it is used**:

| Value | REST (`/markets`) | WebSocket | Notes |
|---|---|---|---|
| `http://127.0.0.1:1080` | ✅ | ✅ | **Recommended.** Zero extra packages. The proxy port must accept `CONNECT` (Clash / v2ray "mixed" ports do). |
| `socks5://127.0.0.1:1080` | ✅ | ⚠️ | REST works, but the websocket client needs `pip install "python-socks[asyncio]"`. Without it the bot logs *"websocket proxy needs python-socks … or use an http:// proxy instead"* and keeps polling over REST. |
| `sock5://127.0.0.1:1080` | ✅ | ⚠️ | Typo for `socks5://` – the bot corrects it automatically and logs a warning. |

The websocket needs a Kalshi API key anyway (it answers `HTTP 401` without
one), and the REST fallback is fully keyless – so on a blocked network the
`http://` form is the one that needs nothing else installed.

Diagnose it with `python scripts/probe_kalshi.py` – it prints one line per
host and says whether the network or the bot is at fault.

#### The 2026 API payload shape

Kalshi changed the market payload in 2026; the bot reads both the old and
the new shape:

| Field | Old payload | New payload (2026) |
|---|---|---|
| Timestamps | epoch seconds (`1000`) | ISO-8601 (`"2026-12-11T09:45:00Z"`) |
| Prices | integer cents (`74`) | dollar strings (`"0.7400"` in `yes_bid_dollars` etc.) |
| Strike | `yes_sub_title` | `floor_strike` + `no_sub_title` ("Target Price: $3,725.50") |
| Volume | `volume` (int) | `volume_fp` (float string) |
| `series_ticker` | present | **gone** from the market object – the bot injects it from the series it asked for |

A quote of `0.0000` means "no market here", not "free" – the bot treats it
as a missing quote instead of a 0c price.

A `*_dollars` field is always a **dollar** price: `"1.0000"` is $1.00 = 100c,
never 1c. The old payload fields (`yes_bid` etc.) stay cent prices.

> **Settlement source.** Kalshi resolves these contracts against its own
> Pyth feed (`Metal.Index.1OZGOLD/USD` for gold, `Metal.Index.SILVER/USD`
> for silver), while this bot watches the spot feeds `Metal.XAU/USD` /
> `Metal.XAG/USD` (the index feeds are behind a paid entitlement). The two
> prices track each other closely but are not identical, so the bot's
> "price above/below the target" test is a close approximation, not the
> exact settlement input.

---

## 3. Install

```bash
cd kalshi15m-alerts
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
cp .env.example .env      # then fill it in
```

`.env`:

```
TELEGRAM_BOT_TOKEN=1234567890:AAxxxxx
TELEGRAM_CHAT_ID=123456789          # your numeric chat id (@userinfobot)
TELEGRAM_EXTRA_CHAT_IDS=            # optional, comma separated
PYTH_API_KEY=...                    # REQUIRED (free)
KALSHI_API_KEY_ID=                  # optional - websocket only
KALSHI_PRIVATE_KEY=
```

---

## 4. Run it

```bash
# 1) sanity check: what do the feeds return right now?
./.venv/bin/python -m k15m.main --mode probe

# 2) demo: write a synthetic session and replay it (no network)
./.venv/bin/python -m k15m.main --mode demo --replay logs/demo_session.jsonl
./.venv/bin/python -m k15m.main --mode replay --replay logs/demo_session.jsonl

# 3) paper mode: live feeds, but alerts are only printed (and journalled)
./.venv/bin/python -m k15m.main --mode paper

# 4) live mode: real alerts on Telegram
./.venv/bin/python -m k15m.main --mode live

# 5) live mode while also recording the raw feed, so you can replay later
./.venv/bin/python -m k15m.main --mode live --record logs/session.jsonl
```

Useful flags: `--config`, `--settings`, `--logbook`, `--data-dir`,
`--dry-run`, `--log-level`, `--log-file`.

### Watching the alerts without Telegram

Until `TELEGRAM_BOT_TOKEN` is filled in, the alerts are printed to the
console and written to two places:

| Where | What |
|---|---|
| `logs/bot.log` | the whole rotating log (console output as well) |
| `logs/alerts.csv` | one row per alert – ticker, direction, entry price, TP target, outcome, P/L |

```powershell
# follow the live log
Get-Content logs\bot.log -Wait -Tail 20

# just the alerts
Get-Content logs\alerts.csv -Wait
```

The log file is configured in `config.yaml` → `logging.log_file` (set it to
`""` for console only); it rotates at `logging.log_max_mb` and keeps
`logging.log_backups` old files. `--log-file <path>` overrides it.

### "Why did it not alert?"

A quiet bot is ambiguous: maybe the setup simply did not trigger, maybe the
feed is dead, maybe the contract was never found. Every minute the bot logs
one line per asset that answers exactly that:

```text
[gold] watching KXGOLD15M-26DEC110515-15 | price 3725.564 (target 3730.060) | YES 15c / NO 92c | 6.0 min left | no alert: dip: YES ask 43c > 15c | momentum: underlying moved +0.051% (< 0.15%) | fade: price -0.018% vs target (< 0.03%)
```

Reading it from the left: the contract being watched, the underlying price
versus the contract's target, both order book asks, the time left in the
window, and then – per setup – the exact condition that was not met. The
reasons are written by the setup evaluators themselves, so they can never
drift away from the thresholds that actually run.

The same line also covers the "nothing to do at all" cases:

| Line | Meaning |
|---|---|
| `[gold] no contract discovered yet` | Kalshi has not returned a contract for this series yet (proxy problem, wrong series ticker, or the discovery loop is still starting) |
| `[gold] no open window for KXGOLD15M (next listed window closes 2026-12-13T02:00:00Z)` | Kalshi is not listing any window of the series right now – the bot is waiting for the next one, nothing is broken |
| `[gold] Kalshi lists no window for KXGOLD15M right now` | the series has no listed window at all (an upstream listing gap) |
| `[gold] Kalshi API error: connection refused` | the market feed itself is unreachable (proxy / network) |
| `[gold] price feed stale (120s old)` | the Pyth feed stopped; alerts are paused on purpose |
| `[gold] outside trading hours` | the session window is closed |
| `[gold] volume 0 below the minimum 100` | the liquidity gate blocked the contract |
| `... no alert: dip: ...` | the setup ran but one of its thresholds was not met |
| `... dip: FIRED` | that setup fired on this tick |

The interval is `logging.watch_summary_s` (default 60 seconds, `0` turns the
lines off). A summary is also printed once at startup, which is the quickest
way to see whether the bot found its contract.

### Reachable take profits only

A Kalshi binary pays **at most 100¢**, so a take profit above that can never be
filled. Setup B (momentum scalp) therefore only alerts while the scalp still
pays: the entry price must stay at or below `99 - take_profit_cents` (87¢ with
the default +12¢ target). A market that has already run to 98¢ is skipped
with the reason

```text
momentum: YES ask 98c too high for a 12c scalp (need <= 87c)
```

Set `momentum.max_entry_cents` explicitly to override the derived cap. The
shipped config sets it to **40¢** on every asset, because the derived 87¢
means risking 65¢ to make 12¢ — a 1:0.2 bet at the very end of its range.
40¢ keeps the scalp around 1:3. As a
last line of defence the engine downgrades any alert whose take profit would
sit above the payout cap to "hold to expiry" instead of sending a dead
instruction.

### The scalp entry floor (setup B)

Setup B takes a fixed **+12¢** scalp. An entry below 12¢ therefore has to
nearly double to reach its target, and in the recorded journal that never
happened - those alerts were dead entries that could only lose.

`momentum.min_ask_cents` is that floor. The shipped config sets it to **12**
on every asset (it used to be 3, i.e. "anything but a 0-2¢ market").

| entry price | alerts | hits | P/L |
|---|---|---|---|
| ≤ 11¢ | 7 | 0 | -37¢ |
| ≥ 12¢ | 11 | 10 | +101¢ |

**This is an in-sample number.** The threshold was picked after looking at
those 18 recorded momentum alerts, so it describes the sample, it does not
prove an edge. The sensitivity sweep (fade off, no window cap) shows how flat
and how noisy that sample is:

| floor | alerts | P/L |
|---|---|---|
| 3¢ (old) | 22 | +53¢ |
| 9¢ | 16 | +79¢ |
| **12¢ (shipped)** | **15** | **+90¢** |
| 15¢ | 14 | +78¢ |
| 18¢ | 14 | +78¢ |
| 20¢ | 13 | +97¢ |

A 20¢ floor scored better than 12¢ - on two alerts less. The floor is a
guard against structurally dead entries, not a parameter to be tuned to the
optimum of a 100-alert sample, so 12¢ ships: it keeps most of the sample and
does not hinge on a single observation.

Note the shape of the setup at the floor: 12¢ in for 12¢ of profit is a 1:1
bet, so the scalp needs a ~50 % hit rate to break even there (at the 40¢
entry cap it is 1:3 and needs ~25 %). The recorded ≥12¢ entries hit 10 of 11.

### The dip take profit (setup A)

Setup A (dip reversal) used to be the only setup without an exit: it was held
to the expiry and paid only when the settlement price came back to the target.
On the recorded alerts that never happened.

The recorded price path explains it: a dip contract spikes for a moment and
then collapses back towards zero. Holding to the expiry meant holding a
contract that was already worthless. The dip therefore carries a take profit
of **10¢** (`dip.take_profit_cents` in `config.yaml`, tunable at runtime with
`/set <asset> dip_tp <cents>`), so the profit is taken during the spike. When
no spike comes the position is still held to expiry - the old behaviour. A
take profit that would need a price above the 100¢ payout cap is dropped and
the alert falls back to "hold to expiry".

The default comes from a read-only replay of the dip alerts in the journal
(`scripts/tune_dip_tp.py`, see 7.3). The verified sample is **three alerts**
(the Windows journal contains none): they entered at 11-15¢ and all three
settled **NO**, so holding to expiry paid -40¢.

| take profit | hits (strict) | P/L (strict) | hits (wide) | P/L (wide) |
|---|---|---|---|---|
| 5¢ | 2 | -5¢ | 2 | -5¢ |
| 8¢ | 2 | +1¢ | 2 | +1¢ |
| **10¢** | **2** | **+5¢** | **2** | **+5¢** |
| 13¢ | 2 | +11¢ | 2 | +11¢ |
| 14¢ | 1 | -12¢ | 1 | -12¢ |
| hold to expiry | – | -40¢ | – | -40¢ |

`strict` counts only the candles after the alert minute (the pessimistic end:
the spike was already over when the alert fired), `wide` counts the alert
minute as well (the spike came after the alert). The real result sits between
the two.

Why 10¢ and not the 13¢ that the table likes best: the two alerts that
actually bounced peaked 14¢ and 13¢ above their entry, so 13¢ only fits
because it sits *exactly* on the observed peak of one of them. 10¢ keeps
about 3-4¢ of slack and still turns the same two hits into +5¢ instead of
-5¢. The third alert (a dip that never bounced) is a full loss at any
take profit - the real weakness of this setup is the entry price, not the
exit.

Caveat: the sample is three alerts. This exposes structure, not an edge - re-tune
with 7.3 as more dips arrive.

### Trading one side only (`directions`)

The setups derive their direction from the market: the fade buys the cheap
side, the scalp follows the move. A setup block may now carry a direction
whitelist, so one side can be switched off from `config.yaml`:

```yaml
      fade:
        enabled: true
        directions: ["NO"]      # trade the NO side only
```

The key is optional - without it both sides fire, exactly as before. An empty
list (`directions: []`) trades neither side. A blocked side is reported in the
watch log like every other reason:

```text
fade: direction YES is not enabled for this setup
```

The shipped configuration keeps the mechanism but goes one step further than a
side switch: **every fade is switched off** (`enabled: false` on all nine
assets). The official-settlement review of the recorded fades (see 7.2) is
78 alerts, a 20.5 % hit rate against a 42.3 % break-even rate, and -443¢ -
the setup lost more than the other two setups together.

The `directions: ["NO"]` whitelist stays in every block, so switching a setup
back on still trades the NO side only: NO 38 alerts / 28.9 % / -138¢ against
YES 40 alerts / 12.5 % / -305¢. The code path is unchanged and still covered
by the tests - `enabled: true` per asset brings the setup back.

**The full switch-off is the confirmed setting** (2026-12-13), and the Layer 3
measurement (see 7.7) backs it: over the whole journal of both machines the
fade is the only setup that reaches the sample gate - 97 closed alerts over
3 trading days - at a 24.7 % hit rate against a 43.1 % break-even rate and
-470¢. The NO side on its own is not the exception either (51 alerts,
31.4 % against a 43.9 % break-even, -170¢). The alternatives that were on
the table: keep the NO side with a cheaper entry (≤ 10¢) or leave the
current ≤ 12¢ cap - both trade a setup that is measurably below its
break-even rate, so the setup stays off.

### The per-window alert cap

`risk.max_alerts_per_window` limits how many alerts the bot may send in one
15-minute window, across **all** assets; `risk.alert_window_s` (900) sets the
length of that window. The windows are aligned to the epoch, so they start at
:00, :15, :30 and :45 - the same quarters the Kalshi 15-minute contracts use.
The shipped config sends **at most 2 alerts per window**.

The cap is checked before the per-contract cooldown, so it is the outermost
guard: when it is reached, every setup reports it in the watch log

```text
momentum: window cap reached (2 alerts per 15 min)
```

**Two alerts per window is the confirmed setting** (2026-12-13). It is a
deliberate trade of paper P/L for readability, not a profit rule - see the
table below.

**What it is for:** alert fatigue. A feed glitch or a market-wide move fires
every asset at once, and ten alerts in one quarter is unreadable - and it
correlates the alerts with each other.

**What it is not:** a profit rule. On the recorded journal the cap *costs*
P/L, because the busiest windows turned out to be the profitable momentum
clusters:

| cap | alerts (shipped rules) | P/L |
|---|---|---|
| 0 (off) | 15 | +90¢ |
| 1 | 10 | +57¢ |
| **2 (shipped)** | **13** | **+66¢** |
| 3 | 14 | +78¢ |
| 4 | 15 | +90¢ |

The shipped rules without the cap are 15 alerts and +90¢; with the cap they
are 13 alerts and +66¢. The cap buys fewer, quieter alerts at a price of
24¢ on this sample - a deliberate trade of paper P/L for readability.

Two limits worth knowing:

* **The cap is per machine.** The counter lives in the process and is seeded
  from that machine's journal. A Windows bot and a mac13 bot each count on
  their own, so together they can still send twice the number of alerts. Run
  one bot if you want a hard global cap.
* **A restart does not reset the counter**, but only for the window that is
  running: at startup the bot counts the journal rows of the current window
  and continues from there.

`0` turns the cap off.

### The exit reminder (`stop_loss_cents` / `stop_loss_pct`)

The bot never trades, so it cannot close a position. It can tell you that a
position is in trouble - that is what this reminder is, and nothing more.

Each setup block may carry a stop level, in two ways:

```yaml
      dip:
        stop_loss_cents: 10     # 10¢ below the entry price
        stop_loss_pct: 30       # ... or 30 % of the entry price
```

`stop_loss_cents` is an absolute distance from the entry price,
`stop_loss_pct` a share of it. The absolute value wins when both are set.
Both are **off by default** (the shipped config sets neither).

**The stop loss is a reminder, not a risk control.**  It sends a Telegram
message and nothing else: it does not refuse a further alert, it does not
close anything and it does not enter the risk layer of `k15m/risk.py`.  It
was left off on 2026-12-17, when the risk limits were given their numbers,
because its effect has never been measured.

When the alert is on and the position loses too much, the bot sends one
message per alert:

```text
[gold] ⚠️ EXIT ADVISORY - Dip
Ticker: KXGOLD15M-26DEC091215-30
Buy YES at 12¢ is worth 3¢ now (-9¢, stop level 2¢)
Consider closing the position - the bot does not trade.
```

The rules that matter:

* **It watches the bid of the side you bought** (YES → `yes_bid`, NO →
  `no_bid`), not the mid price. The mid falls back to the last traded
  price, which is not an exit quote at all.
* **The level is read from the configuration every time**, so a restart or a
  runtime `/set` is picked up immediately - it is never a snapshot of the
  moment the alert fired.
* **One message per alert per process.** The flag lives in memory, so
  after a restart an alert that was re-adopted from the journal can be
  reminded about a second time.
* **A take profit wins.** The reminder is checked after the take profit,
  so a contract that just hit its target is never also told to close.
* **An expired contract is skipped.** After the close time Kalshi settles
  the contract itself - there is nothing left to close, so the bot stays
  quiet instead of saying "consider closing" about a contract that is
  already over.
* **Nothing is written to the journal.** The CSV keeps its 21 columns; the
  reminder is a message, not a row.

**How noisy would it be?** The journal has no bid path, so this cannot be
backtested - the honest answer is an upper bound on the affected alerts,
computed from the recorded entries and outcomes:

| stop level | losing alerts it would touch | share of all losing alerts |
|---|---|---|
| 6¢ | 82 | 60 % |
| 8¢ | 75 | 55 % |
| 10¢ | 65 | 48 % |
| 12¢ | 46 | 34 % |

Those are *estimates, not a backtest*: they say how many losing alerts a
stop level would have reached at the end of the contract, not what the
position was worth on the way there. Even the loosest level touches a third
of the losing alerts, so start high (`stop_loss_cents: 12`) if you switch it
on, and treat the first days as noise.

### One setup per contract (`one_setup_per_contract`)

The journal shows two setups stacking on the same contract - once even with
**opposite** directions (buy NO at 15¢ and buy YES at 98¢ on the same
contract, minutes apart). That is contradictory advice, not two tips.

`risk.one_setup_per_contract: true` lets the first setup that fires keep the
contract; the other setups are told why:

```text
momentum: another setup already alerted on this contract
```

It is **off by default**. On the recorded journal it would have refused
**8 alerts** (the contracts that carried two). Which of the two setups was
right is not something the sample can answer, so the guard ships switched
off - turn it on if you would rather have one advice per contract than the
sharper of the two.

A closed position frees the contract again: an alert that hit its take
profit counts as closed (the journal books it as `tp` right away), and so
does an alert that ran to expiry.

The guard works **inside one process**. Two bots on two machines still
advise the same contract twice - that cannot be solved by a single-machine
limit, only by deduplicating the journals afterwards (see 7.7).

### The open exposure cap (`max_open_exposure_cents`)

The second guard caps how much an asset can be into at the same time. The
exposure of an asset is the sum of the entry prices of its alerts that are
still open - what it would cost to open all of them at once.

`risk.max_open_exposure_cents: 30` refuses an alert when the exposure plus
the new entry is over the cap:

```text
momentum: open exposure 20c + 12c > cap 30c
```

The **first alert of an asset always goes through** - the cap limits the
*additional* ones, so a single position is never blocked by its own size.

It is **on since 2026-12-17** (`risk.max_open_exposure_cents: 40`, measured on
366 closed alerts over 6 trading days - see 7.10). On the recorded journal it
refuses **nothing at all**: at 20¢, 25¢, 30¢, 40¢ and 50¢ the number of
refused alerts is 0, because the shipped rules (fade off, momentum entry ≥ 12¢)
never leave much open at the same time. It only earns its keep if you
switch the fade back on or loosen the momentum floor - so it is a guard for
a future configuration, not a fix for a recorded loss. Like every other
limit here it counts **per machine**: a Windows bot and a mac13 bot each
count their own.

### Measuring a setup before you tune it

Every threshold in this bot is worth as much as the sample it was picked
from. `scripts/setup_stats.py` reports, per setup: how many alerts there
were, the win rate, the **break-even win rate** the setup needs, the
expected value, the entry-price distribution and how many trading days the
sample covers - and then it states whether the sample is big enough to draw
a conclusion from: **at least 30 closed alerts over at least 3 trading
days**. Below that line the numbers are printed but marked
"too small - do not tune".

```powershell
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv
```

Over the combined journal of both machines (Windows live + archive, mac13
live + archive, mac13 as the reference) the tool says:

| setup | n | closed | win% | break-even | P/L | days | verdict |
|---|---|---|---|---|---|---|---|
| dip | 10 | 10 | 20.0 % | 54.9 % | −58¢ | 3 | too small |
| fade | 97 | 97 | 24.7 % | 43.1 % | −470¢ | 3 | **sample ok** |
| momentum | 23 | 23 | 65.2 % | 38.2 % | +114¢ | 3 | too small |

The fade is the only setup that reaches the sample gate (97 closed alerts
over 3 trading days) - and it sits far below its break-even rate, which is
the same conclusion the official-settlement review reached (see 4). The
momentum is well above its break-even rate, but with 23 closed alerts it is
still under the gate, so it is a hint, not a result.

**The day count depends on the journals you combine.** The same tool over
the two live journals plus the mac13 archive only (without the two Windows
archive files) reports 102 alerts over **2** trading days, and then every
setup is "too small - do not tune". The number of days is a property of
the files you feed in, not of the setup - so quote the files with the
numbers. See 7.7 for the full output.

### Testing a threshold change without waiting for new alerts (the recorder)

Waiting for real alerts to test a new threshold takes days. The recorder
removes the wait: while the bot runs it writes the raw feed to a JSONL
file, and a replay of that file runs the *same* engine against a *different*
config.

The recorder is **on by default** (`logging.record_while_live: true` in
`config.yaml`, path `logging.record_file`, default `logs/session.jsonl`).
It records in **live and paper mode** alike (both go through the same
loop), and the path is relative to the working directory - so each
machine writes its own `logs/session.jsonl`.
It records three event kinds:

| Event | What it holds | Why a replay needs it |
|---|---|---|
| `pyth` | asset, price, `price_ts` (the publish time) | the price path the setups react to |
| `market` | ticker, target price, yes/no bid+ask, volume | the **quote**, so the replay can evaluate the entry filters (entry floor, ask band, window cap) |
| `tick` | `eval_ts` (the time the live loop evaluated), `w` + `px` (the prices the decision was made on) | the **evaluation point** - a replay evaluates here and only here - and the **prices** it decides on |

The `tick` marker is what makes a replay equal to the live run. The live
loop evaluates once per second with the quotes it has on screen at that
moment; without the marker a replay has to evaluate on every recorded
event, which happens when a price was *published* - a fraction of a second
earlier. Measured on the Windows recording: the quote jumped from 8¢ to 13¢
within 0.36 s, so the old replay entered at 8¢ where the live bot entered
at 13¢, and the alert itself moved by minutes. The recorder writes the
marker after the quotes of that pass and after the evaluation, so a replay
sees exactly what was on screen.

**The marker also carries the prices.** The recorded price path is sampled
to one tick per asset per second, while the Pyth feed itself pushes up to 20
ticks per second and runs about one second ahead of the bot's clock - so a
replay that rebuilds the price path from the file decides on prices that are
up to a second older than the ones the live bot used, which is enough to
move an alert one tick later. The live run therefore *freezes* the prices
of a pass before it evaluates the setups and writes them into the marker:

```json
{"ts": 1765300000.0, "type": "tick", "eval_ts": 1765299999.9,
 "w": [45.0, 60.0],
 "px": {"btc": [46964.15, 1765300000.8, 46964.15, 46910.4, 46880.2]},
 "lo": {"btc": {"60.0": [46880.2, 1765299960.1]}}}
```

- `w` - the look-back windows the setups measured (`bounce_window_s` of the
  dip setup, `window_s` of the momentum setup);
- `px` - per asset: the price the setup saw, the time it was published, the
  price the move is measured from, and the price at the start of every
  window of `w`;
- `lo` - per asset and window: the lowest point of the window (only written
  when a setup measures its bounce off that low).

The replay pins exactly these numbers into the price series before it
evaluates, so it measures the same move the live run measured - down to the
last digit. Freezing the prices in the live run itself is what makes this
possible: a price tick that arrives in the middle of a pass can no longer
change the decision half way through it.

The clock of the marker is kept exactly as the live loop had it
(`eval_ts`), because the replay runs on it. Rounding it to milliseconds
would move the replayed "now" up to half a millisecond away from the live
"now" - the alert would be stamped a fraction of a millisecond off and the
"what am I watching" summary could fire on another pass than it did live.
Rounding it to microseconds still loses a rounding step (about 240 ns at
this magnitude), so the marker stores the timestamp unchanged.

What that buys, measured on the real bot (2026-12-15):

- the live run fired a `dip` alert on btc at `10:55:49.999021` (entry ask 5c,
  price `45317.72140402`, reason *"bounce 0.111% over 60s"*), and the replay
  of the same recording fired **the same alert** with the same ticker, the
  same entry ask, the same price and the same reason;
- over a 170-second window the replay printed the same "what am I watching"
  line as the live run for **every** pass - price, odds, minutes left and the
  full reason text including its percentages - with no line missing and no
  line added;
- a paper run with a deliberately loose threshold (btc and eth, `move_pct`
  0.02) fired two alerts; the replay of the same recording fired **the same
  two alerts**, and every field of the journal - ticker, direction, entry
  ask, take profit, price at alert, minutes left, odds and the full reason
  text - was **identical**, including the alert timestamp and the minutes
  left;
- the live bot with the **production thresholds** fired a `dip` alert on btc
  at `11:40:37` (entry ask 11c, price `45198.06389965`, reason *"bounce
  0.102% over 60s"*), and the replay of that recording fired **the same
  alert** with **every one of the 21 journal fields identical** - ticker,
  direction, entry ask, take profit, price at alert, minutes left, odds,
  the timestamp and the whole reason text;
- the **live bot on mac13** (real Kalshi quotes, production thresholds) fired a
  `dip` alert on btc at `11:40:37.174921` on ticker
  `KXBTC15M-26DEC142245-45` (entry ask 11c, price `45200.38077619`, reason
  *"bounce 0.101% over 60s"*) - the same market minute as the alert above,
  from a different host - and the replay of that recording fired **the same
  alert** with every one of the 21 journal fields identical, including the
  alert timestamp `1797306037.174921` and the minutes left
  `4.380417982737224`;
- that replay was then run again with the **currently deployed code** and
  produced a journal **byte-identical** to the one from the run before the
  last deployment, so the flush change below moved no field.
- the **whole live run on mac13** (2026-12-15 11:46 → 2026-12-16 09:09, real
  Kalshi quotes, production thresholds, nine assets) fired **86 alerts**. Every
  one of them was reproduced by replaying segments of that recording: the
  columns the alert itself writes - ticker, direction, entry ask, take profit,
  price at alert, minutes left, odds at alert and at take profit and the whole
  reason text - came out identical, and so did the alert timestamp, down to
  the microsecond.
- the **live bot on Windows**, restarted on 2026-12-16 with the same code,
  fired a `dip` alert on silver at `09:25:19` on ticker
  `KXSILVER15M-26DEC152030-30` (entry ask 8c, price `42.35756000000001`,
  reason *"bounce 0.546% over 60s"*) - and the replay of that recording fired
  **the same alert** with every one of the 21 columns identical except the
  `settlement_price` (`42.328` against `42.33211`), and with the same
  `outcome` (`tp`) and `pnl_cents` (+10).

Two honest limits. The columns that are filled in **after** the alert, by the
settlement tool, are not part of that: over those 86 rows the odds at expiry
is missing in 4 of the replay rows, the settlement price differs slightly in
68 of them (the live row holds the price the bot read at the close, the
recording samples the feed once per second) and is missing in 4, and the
outcome and the model P/L match in 85 of the 86 - the one row that does not
match is empty in the replay journal, not a different result. And a sample is
a sample: 86 alerts from one run of one configuration is not a proof over
every asset, setup and filter.

One thing to know about the recording: the lines that carry a decision -
the quote snapshots and the tick markers - are **flushed to the file right
away**. A flush every hundred lines would leave up to a minute in the
buffer, and the pass where an alert fired can be in there: a recording
that stops right after an alert would not replay it. (That is not
hypothetical - it is exactly what happened when the first attempt to
reconcile the `11:40:37` alert came back empty.) The sampled price lines
keep the hundred-line flush; they are sampled anyway and the full
resolution is kept in `data/price_<asset>.csv`.

The file is kept small on purpose:

- price ticks are downsampled to **one per asset per second** (the raw feed
  pushes up to 20 ticks/s, which would be ~700 MB/day for nine assets; the
  full-resolution history still lands in `data/price_<asset>.csv`);
- a market snapshot is written **only when the quote changed**;
- one `tick` line per second (about 6 MB/day).

That lands at roughly **3 MB/hour (~74 MB/day)** before the tick markers
were added, and more with them - measured on mac13 with all nine assets
(2026-12-15), not an estimate:

| Part | Per hour | Per day |
|---|---|---|
| `pyth` (sampled prices) | 3.2 MB | 77 MB |
| `tick` (markers **with the prices**) | 2.6 MB | 61 MB |
| `market` (quote snapshots) | 0.8 MB | 20 MB |
| **total** | **6.5 MB** | **157 MB** |

A tick line with the price payload of nine assets is about 750 bytes. The
file grows without bound and is not rotated, so delete or move
`logs/session.jsonl` when the disk gets tight - with 15 GiB free that is
about 100 days. `logs/` is not in git.

**Replay it under another config** - this is the whole point:

```bash
# the recorded file from the live bot
./.venv/bin/python -m k15m.main --mode replay \
    --replay logs/session.jsonl \
    --config config-threshold-test.yaml \
    --logbook logs/replay-threshold-test.csv \
    --log-file ""
```

Three things to get right:

- **always pass `--logbook`.** Without it the replay writes into the live
  journal (`logging.alerts_csv`) and mixes test alerts into the real record.
  Point it at a throwaway file, then compare that file with
  `scripts/report_pnl.py`.
- **pass `--log-file ""`.** The replay otherwise writes into the same
  rotating log file as the running bot, and afterwards you cannot tell the
  two apart. An empty value keeps the output on the console only.
- **the replay only exercises the entry filters.** What is recorded is
  price + quote; the take-profit, the exit alert and the window-cap cost
  are not in the file, so the replay cannot tell you what a threshold
  change would have done to those. It answers "would this alert have
  fired at all, and at what entry price".

A recording made **before** the tick markers existed has none of them. The
replay notices that and falls back to the old behaviour (it evaluates on
every recorded event) and says so in the log - the entry prices of such a
replay can differ from the live run. A file that was started before the
upgrade and continued afterwards is replayed in the old mode up to the
first tick marker and in the exact mode from there on.

A tick marker **without** the prices (a recording made between the two
changes) is the same kind of problem: the replay then decides on the
sampled price path instead of on the price the live bot used, so an alert
can sit one tick earlier or later. The replay counts those markers and
logs an **ERROR** ("This replay is NOT exact.") - it does not pass such a
replay off as an exact one. The same goes for a price payload that cannot
be read (a damaged file or one written by another version).

Two things are still *not* rebuilt exactly by a replay:

- the **filters** that are switched on (`trend`, `correlation`, `dxy`) read
  bars and minute returns that are derived from the sampled price path.
  The replay says so in the log when such a filter is enabled.
- the **exit** side (take profit, stop loss) is not in the file at all.

Everything else - the entry price, the entry time and the decision itself -
is replayed on the numbers the live bot decided on.

The same file can be replayed many times, once per candidate config. That
makes a threshold decision cheap to check - but it does **not** make the
sample larger: it is one recording, so a config that only produces alerts
in a rare window still has few alerts. Judge the result with the same
sample gate as a live journal (4), and treat a replay as evidence about
the *entry* rules only.

---

## 5. Telegram commands (your chat id only)

| Command | Effect |
|---|---|
| `/status` | setups/filters on-off plus every current number |
| `/toggle <asset> <setup\|filter> <on\|off>` | e.g. `/toggle gold momentum off`, `/toggle trend on` |
| `/set <asset> <setting> <value>` | e.g. `/set gold max_entry 12` |
| `/pause` / `/resume` | stop / start all alerts |
| `/alerts` | the last alerts from the CSV journal |
| `/pnl` | the P/L report over the CSV journal (paper P/L, see 7.1) |
| `/help` | command list |

Aliases: setups `a/dip`, `b/momentum`, `c/fade`; filters `trend/htf`,
`correlation/corr`, `dxy/dollar`.
Settings: `max_entry`, `min_entry`, `bounce_pct`, `bounce_window`,
`dip_min_minutes`, `dip_max_minutes`, `dip_max_gap`, `dip_bounce_ratio`,
`dip_tp`,
`move_pct`, `momentum_window`, `max_odds_move`,
`momentum_min_minutes`, `momentum_max_minutes`, `momentum_max_entry`,
`tp_cents`, `fade_min_minutes`,
`fade_extreme`, `fade_cheap`, `fade_spike`, `fade_tp_cents`.

Every change is written to `data/settings.json` (atomic write) and **survives
a restart**. `config.yaml` keeps the defaults; the runtime file overrides it.

Commands from any other chat id are **silently ignored** – the bot does not
answer strangers, so an unauthorised chat learns nothing about it.

---

## 6. Configuration (`config.yaml`)

One file holds everything. The interesting parts:

```yaml
assets:
  gold:
    kalshi_series: "KXGOLD15M"
    pyth:
      symbol: "Metal.XAU/USD"       # index feed needs an extra entitlement
    setups:
      dip:     { enabled: true, max_entry_cents: 15, min_entry_cents: 5,
                max_gap_pct: 0.25, min_bounce_vs_gap_ratio: 0.5,
                take_profit_cents: 10, ... }
      momentum:{ enabled: true, move_pct: 0.15, window_s: 45,
                max_entry_cents: 40, ... }
      fade:    { enabled: true, extreme_cents: 88, cheap_cents: 12,
                directions: ["NO"], ... }
  silver: ...        # identical knobs, separate numbers
filters:
  trend: { enabled: false, timeframe: "1h", fast_ema: 12, slow_ema: 26 }
  correlation: { enabled: false, lookback_minutes: 15, min_abs_corr: 0.5 }
  dxy: { enabled: false, symbol: "DX-Y.NYB" }
```

`risk.per_asset_cooldown_s` (120 s) and `risk.max_alerts_per_hour` protect
against feed glitches and keep two setups on the same contract from stacking
up; `risk.max_alerts_per_window` (2) caps the alerts per 15-minute window
across all assets (see 4); `trading_hours.windows` gates the session (UTC by
default).

### Keys that are easy to miss

| Key | Meaning |
|---|---|
| `mode` | Default run mode (`live` / `paper` / `replay`). The CLI `--mode` overrides it; with no `--mode` the config value is used. |
| `pyth.stale_after_s` | If no price tick arrives for this long the feed is stale. **Alerts are suppressed for that asset** (a stale price is treated as "no data", never as a 0 % move) and a health message is sent. |
| `pyth.startup_grace_s` | Quiet period after a restart (default 60 s) while the websocket connects. Without it the bot would read the price file of the previous run and claim "no price update for 359s" one second after starting. A hard error (missing key, denied entitlement) is reported even inside the grace period. |
| `kalshi.proxy` | Optional HTTP/SOCKS proxy for the Kalshi REST + websocket calls (e.g. `"http://127.0.0.1:7890"`). Needed on networks that cannot reach Kalshi directly. `KALSHI_PROXY` / `HTTPS_PROXY` in `.env` override it. |
| `pyth.history_max_rows` / `pyth.history_max_age_s` | Bounds on the price-history file (`data/price_<asset>.csv`). A 200 ms feed writes ~400 k rows/day, so the file is trimmed on write. |
| `risk.min_contract_volume` | Liquidity gate: only fire an alert when the contract has traded at least this many contracts (`0` = no gate). |
| `news_calendar.mode` | `"pause"` suppresses alerts near a high-impact USD event, `"flag"` still sends the alert but tags it `⚠️ NEWS: …`. |
| `logging.alerts_csv` / `logging.record_file` / `logging.record_while_live` | Journal path, recorder path, and whether the raw feed is recorded while live. |
| `telegram.allowed_chat_ids_env` | Name of the env var holding the allowed chat id(s). |
| `<asset>.setups.<setup>.directions` | Optional whitelist of the trade directions a setup may use, e.g. `directions: ["NO"]`. Without the key both sides fire; an empty list trades neither side (see 4). |
| `<asset>.setups.momentum.min_ask_cents` | Entry floor for the scalp. The shipped config uses `12`: the recorded entries below 12¢ never reached their +12¢ target (in-sample, see 4). |
| `risk.max_alerts_per_window` / `risk.alert_window_s` | Cap on the alerts per window across **all** assets (`2` per `900` s in the shipped config, `0` = no cap). The windows are aligned to the contract quarters. The counter is per machine, not global (see 4). |
| `health.re_notify_s` | How often an unchanged feed problem is repeated. The **first** message of an outage always goes out; after that the same problem is repeated with this interval (`21600` s = 6 h in the shipped config, `0` = one message per outage and nothing more). The old hard-coded 600 s meant ~600 messages a day for the two permanently dead metal feeds. |
| `risk.one_setup_per_contract` | `true` lets only the first setup keep a contract, so two setups (or two opposite sides) cannot advise on the same contract. `false` in the shipped config (see 4). |
| `risk.max_open_exposure_cents` | Cap on the open exposure of one asset, in cents - the sum of the entry prices of its alerts that are still open. `0` = no cap; the first alert of an asset always goes through. Per machine (see 4). **`40` in the shipped config since 2026-12-17** (see 7.10). |
| `risk.max_trade_cents` | The biggest stake one alert may risk, in cents. `0` = no cap. **`40` in the shipped config since 2026-12-17** (see 7.10). |
| `risk.max_total_exposure_cents` | The biggest open exposure over all assets, in cents. `0` = no cap. **`100` in the shipped config since 2026-12-17** (see 7.10). |
| `risk.max_daily_loss_cents` | The daily circuit breaker: at or below −Xc of realized daily P/L no further alert is advised. `0` = no breaker. **`150` in the shipped config since 2026-12-17** (see 7.10). |
| `risk.max_daily_alerts` | The biggest number of alerts of one day. `0` = no cap. **`100` in the shipped config since 2026-12-17** (see 7.10). |
| `<asset>.setups.<setup>.stop_loss_cents` | Distance from the entry price, in cents, at which the bot sends the **exit reminder**. `0`/absent = no reminder. The bot never closes anything (see 4). |
| `<asset>.setups.<setup>.stop_loss_pct` | The same level as a percentage of the entry price (e.g. `30` = 30 % below the entry). `stop_loss_cents` wins when both are set. `stop_loss_pct` is a percentage **of the entry price**, not of the contract value (see 4). |
| `depth.enabled` | Capture the order book depth around every entry and every take profit (see 7.9). Off by default in the code - a missing key and `false` mean the same thing. **On in the shipped config since 2026-12-17.** |
| `depth.csv` | Where the depth samples go (default `logs/depth.csv`). |
| `logging.record_max_mb` | The raw recording is rotated when it grows past this size (default **64** MB, see 7.11). `0` = never rotate. |
| `logging.record_backups` | How many rotated segments are kept next to the live recording file (default **3**). The oldest one is deleted. |
| `logging.stderr_file` | Where the standard error of the process goes when it is not a terminal (default `logs/bot.stderr.log`); it is rotated by size and the file that is already there is moved aside, never truncated. Empty = leave the standard error alone (see 7.11). |
| `logging.stderr_max_mb` / `logging.stderr_backups` | The size at which that file is rotated (default **5** MB) and how many old ones are kept (default **3**). |
| `dedup.enabled` | Whether the second box is kept quiet for a contract the first box already alerted on (see 7.11). **Off by default.** A broken configuration logs a warning and stays off. |
| `dedup.backend` | `file` (the shared place is a directory this machine writes) or `ssh` (the shared place lives on the other box; `scripts/claim_alert.py` makes the atomic claim there). |
| `dedup.directory` / `dedup.ttl_s` / `dedup.timeout_s` | The shared place, how long a claim silences the other box (default 900 s) and how long the ssh backend waits (default 15 s). |
| `dedup.host` / `dedup.remote_cwd` / `dedup.script` / `dedup.python` | The other box, the working directory of the remote command, the script that claims there and its python - the ssh backend only. |
| `settlement.min_minutes_left` | No new alert is advised with less than this many minutes left on the contract - Kalshi rejects orders that are placed close to the close (`MARKET_INACTIVE`). `0` = no guard. **`2` in the shipped config, and it cuts nothing today** (the dip setup already needs 4 minutes); see 7.12. |
| `settlement.use_official_result` | Book Kalshi's own result of a closed contract instead of the bot's own reading of the price at the close. **Off by default in the code** - with it on, the bot waits for the finalization of the market and books its verdict (see 7.12). **On in the shipped config since 2026-12-19.** |
| `settlement.official_grace_s` | How long the bot waits for Kalshi to finalize a closed contract before it settles the alert from its own price and says so in the notes (default `120` s). |
| `node.id` | The name of this machine in the alerts and in the notes of the journal (see 7.11). **Do not write it into the shared `config.yaml`** - both machines read the same file and would then have the same name. Use the environment variable `K15M_NODE_ID` instead. |
| `node.alert_enabled` | `false` lets this machine record and measure but send no Telegram alert - the way to stop the second box from doubling every signal (see 7.11). `true` (the default) sends everything. |
| `official.enabled` | Switch for the official reference sources (CF Benchmarks + Pyth, see 7.13). **Off by default** - with it off the bot opens no socket, sends no request and the journal stays byte for byte as it was. |
| `official.transports` | The transport **per asset**: `cf_ws` (the CF Benchmarks websocket), `cf_rest` (the CF Benchmarks REST passthrough, 50 read tokens per request) or `pyth_ws` (the Pyth websocket). One global switch could only ever serve one of the two families - the crypto series live in the CF feed, the metal series in the Pyth feed. A series the bot does not know gets no transport. |
| `official.cf_index_ids` / `official.pyth_underlyings` | Override the index ids of the CF Benchmarks feed (`BRTI` for BTC) or the underlying tickers of the Pyth feed (`Metal.Index.1OZGOLD/USD` for gold). Without an override the shipped values are used. |
| `official.rest_cache_s` | How long a REST passthrough reading is cached (default **900** s = one contract window). Every request costs 50 read tokens, so it is read once per window and not per alert. |
| `official.max_age_s` | How old a reading may be before it says nothing about the contract that is running now (default **900** s = one contract window). A settlement basis of an *earlier* quarter is never used as the basis of the current one. |

### Adding another 15-minute series (SPX, WTI, copper, …)

**Config only – no code change.** Copy an existing asset block, change the
series ticker and the Pyth symbol.

**Which 15-minute series actually exist?** A sweep of the whole Kalshi series
catalogue (December 2026) found 54 series with `frequency=fifteen_min`, but
Kalshi does **not** list a window for every one of them at every time. On a
typical day the ones that had a live contract were:

| Series | Underlying | Pyth spot feed | Note |
|---|---|---|---|
| `KXBTC15M` | Bitcoin | `CRYPTO.BTC/USD` | deepest book |
| `KXETH15M` | Ether | `CRYPTO.ETH/USD` | |
| `KXXRP15M` | XRP | `CRYPTO.XRP/USD` | |
| `KXSOL15M` | Solana | `CRYPTO.SOL/USD` | |
| `KXDOGE15M` | Dogecoin | `CRYPTO.DOGE/USD` | thin book |
| `KXBNB15M` | BNB | `CRYPTO.BNB/USD` | thin book |
| `KXHYPE15M` | Hyperliquid | `CRYPTO.HYPE/USD` | thin book |
| `KXWTI15M`, `KXBRENT15M`, `KXNATGAS15M` | oil, gas | – | Pyth feed gated or inactive |
| `KXGOLD15M`, `KXSILVER15M` | gold, silver | `Metal.XAU/USD`, `Metal.XAG/USD` | metal *index* feeds need the paid `pyth-indices` entitlement |

The seven crypto series are already wired up in `config.yaml` as `btc`, `eth`,
`xrp`, `sol`, `doge`, `bnb` and `hype`. They are the standby coverage for the
days on which a metals series has no listed window at all.

Two things that cost real debugging time:

1. **The crypto feeds need the `real_time` Lazer channel.** The Pyth
   catalogue ships it as `min_channel` and the code uses it automatically.
   Subscribing to a crypto feed on `fixed_rate@200ms` is silently accepted
   and silently delivers nothing – the feed just looks "stale".
2. **The crypto contracts settle on CF Benchmarks, not on Pyth.** The rules
   read *"the simple average of the sixty seconds of CF Benchmarks' BRTI …
   "*, while the bot watches the Pyth spot feed. The contract's *Target
   Price* and the bot's price therefore differ by roughly 0.1 % – 0.25 %.
   The momentum setup never uses the target price and is the most robust of
   the three setups on these markets.

```yaml
  bitcoin:
    enabled: true
    label: "BITCOIN 15M"
    kalshi_series: "KXBTC15M"
    pyth:
      symbol: "CRYPTO.BTC/USD"
    setups: { ...same shape... }
```

---

## 7. The CSV journal (`logs/alerts.csv`)

`alert_ts, alert_ts_iso, asset, setup, ticker, target_price, direction,
entry_ask_cents, max_entry_cents, tp_cents, tp_target_cents, price_at_alert,
minutes_left, filters, odds_at_alert, odds_at_tp, odds_at_expiry,
settlement_price, outcome, pnl_cents, notes`

`outcome` is `tp` (take-profit hit), `win`, `loss` or `unknown`;
`pnl_cents` is the paper profit in cents per contract.

The **notes** column carries a few markers that are appended at the end, so the
reason of the alert stays in front where the report reads it:

| marker | what it means |
|---|---|
| `node=<name>` | which machine raised the alert (see 7.11) |
| `src=official` | the row was settled on **Kalshi's own result** |
| `src=bot` | the row was settled on the bot's own reading of the price |
| `src=tp_exit` | the row was closed by the take-profit rule |

`src=` was added on 2026-12-19 (P1-3 / P2-1).  A row without the marker is an
older row and is read the way it always was - the report and the statistics of
the old journals do not change.

### 7.1 Showing the P/L detail (read-only, works next to a running bot)

The journal already holds the whole life cycle of every alert, so the report
only has to *read* it. The report process never talks to Kalshi, never sends
Telegram and never touches a trading endpoint - so you can run it while the
bot keeps running, **without restarting the bot**:

```powershell
# full report: one line per alert + summary + breakdown
.\.venv\Scripts\python.exe -m k15m.main --mode report

# only the last 20 alerts in the detail table
.\.venv\Scripts\python.exe -m k15m.main --mode report --limit 20

# machine readable
.\.venv\Scripts\python.exe -m k15m.main --mode report --json
```

The path defaults to `logging.alerts_csv` in `config.yaml`; `--logbook` points
it at another file. A standalone script does the same thing and takes the CSV
as its first argument - handy when you copy the journal off the other machine:

```powershell
.\.venv\Scripts\python.exe scripts\report_pnl.py logs\alerts.csv
```

After a restart the running bot also answers `/pnl` on Telegram with a short
version of the same report.

What the numbers mean:

* `pnl_cents` is the paper profit of **one contract**, in cents, without fees
  and without slippage.
* `tp` means the take-profit level was reached; the profit is `tp_cents`
  (`tp_target_cents - entry_ask_cents`), assuming the position could be closed
  at the target price.
* `win` means the contract settled in our favour at expiry - a binary pays
  100c, so the profit is `100 - entry_ask_cents`.
* `loss` means it settled against us - the loss is `-entry_ask_cents`.
* `unknown` books nothing, and an empty outcome means the alert is still open.
* The hit rate counts `tp + win` over the closed trades; open trades are not
  counted as wins or losses.

Where the win/loss rows come from - the report says this line by line:

* A row that was booked from **Kalshi's official settlement** says so in its
  notes (`settled with the official Kalshi result` or
  `official settlement backfilled ...`). Kalshi's own finalized result decides
  the row.
* Every other win/loss row was settled from the **bot's own reading** of the
  underlying price at the close. On the crypto series Kalshi settles against
  the CF Benchmarks 60 second average while the bot watches the Pyth spot, so
  thin rows can disagree with the real result.
* `tp` is **not** a settlement: it is the bot's own exit at the take-profit
  price.

As long as no row was booked from the official result, the report keeps the
old wording ("win/loss is the bot's own reading of the price at the close").
Once official rows are in the journal, the caveat block and the
`== By settlement source (win/loss rows) ==` table list the two kinds
separately. The JSON output carries the same split per row in the `source`
field (`official` / `bot` / `tp_exit` / `none`).

### 7.2 Checking the journal against Kalshi's official results (read-only)

The report above trusts the journal. The reconciliation tool does not: it
asks Kalshi what the official result of every settled contract was and
compares it with what the bot booked.

```powershell
.\.venv\Scripts\python.exe -m k15m.reconcile
.\.venv\Scripts\python.exe -m k15m.reconcile --include-tp
.\.venv\Scripts\python.exe -m k15m.reconcile --json
```

It is read-only by construction: one `GET /markets/{ticker}` per contract
through the same client the bot uses (so the client's read-only guard
applies), and **the alert journal is never modified** - the comparison goes
into a sidecar file `logs/reconciliation.csv`.

What you get:

* `agree` / `disagree` - how often the bot's win/loss label matches Kalshi's
  official result. A mismatch means the bot read a different price than the
  one it settled against, so that row's label *and* its P/L are wrong.
* `the take-profit rule saved` - for the take-profit exits the tool also
  shows what the position would have been worth if it had been held to the
  expiry. This is what tells you whether the take-profit is doing the work.

The probe needs network access to Kalshi (through `kalshi.proxy` if your
host cannot reach it directly).

### 7.3 Re-tuning the dip take profit (read-only)

`scripts/tune_dip_tp.py` replays the real price path of every dip alert in the
journal and shows what a different take profit would have produced:

```powershell
.\.venv\Scripts\python.exe scripts\tune_dip_tp.py
.\.venv\Scripts\python.exe scripts\tune_dip_tp.py --logbook logs\alerts.csv --levels 1-12
```

It reads the journal and asks Kalshi for the public candlesticks of those
contracts (`GET /series/{series}/markets/{ticker}/candlesticks`) through the
same read-only client the bot uses, so the read-only guard applies. The
journal is not modified.

Two readings are printed for every level: `strict` (only the candles after the
alert minute) and `wide` (the alert minute included). They bracket the
sampling uncertainty of the 8-second poll - the real result sits between them.
The last candle of a settled market reports a 100¢ ask; that is a settlement
sentinel and not a tradable quote, so it is dropped.

An alert that was already closed at its take profit has no expiry outcome of
its own, so the tool asks Kalshi for the official result of that contract and
uses it to value what holding to expiry would have paid. Without that, the
counterfactual silently dropped the only trade that actually hit its target.

Relative paths (`.env`, `config.yaml`, `logs/alerts.csv`) are resolved against
the checkout, so the tool also works when it is started from another directory.

**TLS on hosts without a default CA bundle.** `aiohttp` builds its SSL context
at *import* time, so `SSL_CERT_FILE` has to be exported before it is imported -
`load_dotenv()` inside the program is too late. `k15m/bootstrap.py` therefore
exports `SSL_CERT_FILE` from the `.env` file before `aiohttp` is imported (and
rebuilds the cached context if aiohttp was already loaded). On macOS with
Homebrew Python put this in your `.env`:

```
SSL_CERT_FILE=/etc/ssl/cert.pem
```

Without it every HTTPS call fails with a certificate error - the client now
reports that as a TLS problem instead of blaming the network.

### 7.4 Splitting the journal into eras (archiving)

When the rules change - a new take profit, new filters, new assets - the P/L
of the alerts from *before* the change is not comparable with the P/L after
it. (The archived era contains dip alerts without a take profit at all, so
their P/L says nothing about the 10¢ rule.) The journal format never changes,
so the two eras are kept apart in **files**:

```powershell
.\.venv\Scripts\python.exe scripts\archive_journal.py --before 2026-12-12T17:50
```

* the rows before the cut-off move to `logs/archive/alerts-legacy-through-<stamp>.csv`
  - the same 21 columns, so every read-only tool can read it;
* the live journal keeps the new era and the bot appends to it from then on;
* a `.meta.txt` sidecar records the cut-off, the row counts and the P/L of
  the archived era.

Safety: the archive is written **first**, the live journal is replaced
atomically, and the archive is aborted if the journal changed in the
meantime. Alerts that are still open stay in the live journal (the running
bot owns their state) unless `--keep-open` is asked for. `--dry-run` shows
what would happen. Local files only - no network, no trading.

Read both eras together (they are merged by alert time and the source is
shown per row):

```powershell
.\.venv\Scripts\python.exe scripts\report_pnl.py logs\archive\alerts-legacy-through-20261212-1750.csv,logs\alerts.csv
.\.venv\Scripts\python.exe -m k15m.main --mode report --since 2026-12-12T17:50
```

#### Every live start archives the previous run

`python -m k15m.main --mode live` does that by itself: before the bot starts,
the rows of the last run move to `logs/archive/alerts-through-<stamp>.csv`
(same 21 columns, plus the `.meta.txt` sidecar) and the live journal starts
again with an empty header. The P/L report of the running bot - the CSV
report, `--mode report` and the Telegram `/pnl` - then shows **the alerts of
this run only**, and every older run keeps its own archive file.

* The archive is written first and the live journal is replaced atomically,
  so a crash cannot lose rows; if the journal changed while the archive was
  written, nothing is moved and the error is logged.
* Alerts that were still open when the bot stopped move into the archive as
  well (`logging.archive_include_open: true`, the default). They are not
  settled by the bot then, but their rows are not lost - check them against
  Kalshi's official results with
  `python -m k15m.reconcile --logbook logs\archive\alerts-through-<stamp>.csv`.
  With `logging.archive_include_open: false` they stay in the live journal
  and are settled after the restart (see 7.5).
* `logging.archive_on_start: false` switches the automatic archive off.
* Paper mode (`--mode paper`) never archives: it writes to the same journal
  and would take it away from the bot that is really running.
* Stop the bot before starting a new one - two live processes on one journal
  write to the same file.

---

### 7.5 A restart in the middle of an alert (restart recovery)

The take profit and the settlement of an alert are handled by the process
that fired it. If the bot is restarted in between, the new process has no
memory of that alert - and the journal row stayed `open` forever.

The bot now re-adopts those rows itself, on startup and once a minute
afterwards:

* Kalshi has **finalized** the contract -> the official result is booked
  (`outcome`, `pnl_cents` and a note in `notes`). The `settlement_price`
  column stays empty: it holds the price the bot read itself, the two are
  never mixed up.
* the contract is **still running** -> the alert is rebuilt and watched
  again, so the take profit and the expiry are handled as usual.
* the contract **expired but Kalshi has not finalized it yet** -> nothing is
  written; the row is retried until the official result shows up.

Only `GET /markets/{ticker}` is used for this - read-only, never a trading
endpoint. The journal format does not change, and the check is idempotent:
running it twice changes nothing.

The same repair without restarting the bot (it backs the journal up first):

```powershell
.\.venv\Scripts\python.exe scripts\claim_open_alerts_once.py
```

### 7.6 Replaying the fade take profit (read-only)

`scripts/tune_fade_tp.py` replays the real price path of the recorded fades
and shows what a different take profit would have paid, split by side:

```powershell
.\.venv\Scripts\python.exe scripts\tune_fade_tp.py
```

It works like 7.3 (same read-only Kalshi client, the journal is not touched)
but it is direction aware: the candlestick feed has no NO ask, so the NO peak
is derived as `100 - min(yes_bid.low)` - the same derivation the bot uses for
`no_ask`, so it is off by at most 1¢.

The result is why the fade was switched off rather than re-tuned: under the
strict reading every take profit from 10¢ to 30¢ is negative on the NO side
(-140¢ at best) and worse than holding to expiry (-128¢); under the wide
reading 10¢ looks positive (+129¢) and 12¢ is flat (+8¢). Two readings that
disagree cannot decide the question, and 38 of the 78 recorded fades were
settled NO - the side the wide reading flatters. See 4.

### 7.7 Measuring a setup (the Layer 3 statistics)

`scripts/setup_stats.py` reads the journal and reports what every setup has
actually done so far. It is read-only: no network, no Telegram, no trading
endpoint, safe to run next to a live bot.

```powershell
# one journal
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv

# the journal plus the archived eras
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv logs\archive\alerts-*.csv

# machine readable
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv --json
```

The output has three blocks: per setup, per setup **and side**, and per
asset. Each line carries the number of alerts, the number of closed ones,
the win rate, the break-even win rate, the P/L, the expected value, the
entry-price range and the number of trading days - and a verdict:

```text
A threshold may only be moved when a setup has at least 30 closed alerts over at least 3 trading days.  Below that the numbers above are noise.
```

Above those blocks the tool prints what the run as a whole was worth: the
hit rate **with its 95% interval**, the payoff (average win against average
loss), the profit factor, the money that was put in (one contract per alert,
at the entry price), the **ROI on that turnover**, the expected value per
alert, the largest drop of the cumulative P/L, the longest losing streak and
how much of the result comes from the alerts that expired in the money -
those pay the whole stake, so a few of them can carry a whole run. Two more
tables break the sample down by **side** and by **entry price**, and the last
line repeats the whole thing **without** the alerts that expired in the
money, which is the number that says how much of the result depends on a
handful of big wins.

```text
win rate 69.8% (95% CI 59.4%-78.5%)   avg win +14.8c / avg loss -16.3c
payoff 0.91   profit factor 2.10   breakeven win rate 52.4%
capital 1608c (one contract per alert)   P/L +465.0c   ROI on turnover 28.9%   EV +5.4c
max drawdown 133c   longest losing streak 5   alerts that expired in the money: 3 (+241.0c)
```

(The numbers above are the 86 alerts of the mac13 run of 2026-12-15/16.  The
P/L is the paper P/L of the bot: one contract per alert, without fees or
slippage, and every win and loss is settled from the price the bot itself
read, not from an official settlement.)

**Two machines, one journal.** A Windows bot and a mac13 bot watch the same
markets and report the same signals, so their rows must not be added up.
The tool therefore deduplicates by `(ticker, setup, direction)`: one
contract, one setup and one side is one signal, however many bots saw it.
The entry price is deliberately *not* part of the key - two bots that see
the same signal a second apart quote slightly different prices, and that is
the same alert. `--reference` names the journal that wins when the same
alert shows up twice; use the mac13 journal as the reference.

Over the combined journal of both machines (Windows live + the two Windows
archive files, mac13 live + mac13 archive, mac13 as the reference) the tool
reports **130 alerts over 3 trading days**, 87 duplicate rows dropped:

```text
SETUP               n closed   win% breakeven      P/L      EV        entry days  VERDICT
dip                10     10  20.0%     54.9%   -58.0c   -5.8c       4c-15c    3  too small - do not tune
fade               97     97  24.7%     43.1%  -470.0c   -4.8c       5c-15c    3  sample ok
momentum           23     23  65.2%     38.2%  +114.0c   +5.0c       3c-98c    3  too small - do not tune
```

Read it as a description of the past, not as a verdict on the setups. The
fade is the only setup that clears the gate - 97 closed alerts over 3
trading days - and it is far below its break-even rate: that is a result,
and it is the same one the official-settlement review reached (see 4). The
momentum is above its break-even rate, but at 23 closed alerts it is still
under the gate, so it stays a hint.

**The day count follows the files you feed in.** Over the two live journals
plus the mac13 archive only - without the two Windows archive files - the
same tool reports 102 alerts over **2** trading days, and then every setup
is "too small - do not tune". Quote the journals with the numbers.

The break-even rate is the win rate the setup needs to make the recorded
average win pay for the recorded average loss
(`average loss / (average win + average loss)`), so "win% above break-even"
is the only comparison that is fair between a cheap setup and an expensive
one.

### 7.8 The same measurement with the official fee (opt in)

The numbers above are gross: one contract per alert, no fee, no slippage.
Kalshi charges a quadratic fee on every matched trade, and on a 14c entry
with a 12c take profit the fee of the two legs is about 2c - a sixth of the
profit.  A strategy measured without the fee is a different strategy, so the
fee is in the measurement too - but only when it is asked for:

```powershell
# the plain report (unchanged, byte for byte)
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv

# the same measurement with the official fee in it
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv --fees

# the take profit exit priced at the ask the bot actually saw
.\.venv\Scripts\python.exe scripts\setup_stats.py logs\alerts.csv --fees --fee-source observed
```

The block is **appended at the end** of the report, so the plain report stays
byte for byte what it was and the two machines (and an older run) stay
comparable with it:

```text
MODEL                         n  legs  entry fee   exit fee  total fee      booked         net     ROI
------------------------------------------------------------------------------------------------------
direct member                86   143     87.55c     81.76c    169.31c     465.00c     295.69c   18.4%
non-direct member            86   143    123.00c    112.00c    235.00c     465.00c     230.00c   14.3%
direct member, maker exit    86   143     87.55c      0.00c     87.55c     465.00c     377.45c   23.5%
```

(The 86 alerts of the mac13 baseline, with the **gross** booked P/L of the
journal.  With Kalshi's own settlement the same sample is +165c, and the
direct member nets **−4.31c** - the difference between 465c and 165c is
3 rows the bot settled differently than Kalshi did.  See
`docs/live-trading-plan.md`.)

The fee is the one of the official schedule
(`fees = M x 0.07 x C x P x (1-P)`, page 2 of the fee PDF), with the balance
change put on the user's grid ($0.0001 for a direct member, $0.01 for a
non-direct member) and the fee being what is left of it.  A **maker** take
profit exit is free on the `KX*15M` series (they are not in the "Non-Standard
Fees" table, so the maker multiplier is 0).  The model is `k15m/fees.py`; it
uses `Decimal`, because a binary float can put a leg on the wrong side of a
grid boundary.

### 7.9 The order book depth sidecar (`logs/depth.csv`)

The journal holds the top of the book (the four prices and the volume) but not
the **size that stood behind a price**.  So a take profit is booked at the
target price of the alert, and nothing in the recorded data can say afterwards
whether one contract could really have been filled there.  `k15m/depth.py`
closes that gap for the alerts of the future: it reads the book around every
entry and every take profit and writes it to its own file.

**The journal does not change.**  It keeps its 21 columns; the depth goes into
`logs/depth.csv` with 22 columns of its own, so every reader of the journal
keeps working.

```text
ts_iso, ticker, asset, event, direction, source,
yes_bid_cents, yes_bid_size, yes_bid_depth3,
yes_ask_cents, yes_ask_size, yes_ask_depth3,
no_bid_cents,  no_bid_size,  no_bid_depth3,
no_ask_cents,  no_ask_size,  no_ask_depth3,
yes_levels, no_levels,
sampled_ts_iso, sample_delay_s
```

| Column | Meaning |
|---|---|
| `event` | `entry` (right after an alert was sent) or `exit` (right after a take profit was booked) |
| `*_cents` | the price, in cents, with the sub-cent tick of the market (the `KX*15M` books have a 0.1 ¢ step, so `45.20` is a real price, not `45`) |
| `*_size` | the size at the best price, **in contracts** - not in dollars (the API calls it `count_fp`) |
| `*_depth3` | the summed size of the three best levels of that side |
| `*_levels` | how many levels the side had |
| `ts_iso` | the moment of the **event** - the alert, or the take profit.  This is the time the sample is matched by |
| `sampled_ts_iso` | the moment the book was **really read**.  The lookup is a HTTP round trip that happens after the event, so the two are seconds apart |
| `sample_delay_s` | how many seconds the two are apart |

**Why the two times are written down.**  A 15-minute crypto market can move a
whole cent between the alert and the answer of the order book: the first live
capture of this bot showed an entry that the engine read at 38 ¢ while the
book that came back a few seconds later already asked 62 ¢.  A row that only
carried the time of the event would have attached those prices to the wrong
moment, and a reader could not have seen it.  `ts_iso` therefore stays the time
of the event (it is what the matching needs), and `sampled_ts_iso` says when
the prices were true.

**A file of an older build is not written into.**  The recorder compares the
header of the file with the columns of this build and refuses to append when
they differ: a row written under a shorter header would be read in the wrong
columns - the size of the best bid would be read as the depth of three levels.
A live start **moves such a file aside** into `logs/archive/depth-through-<stamp>.csv`
and begins a new one, so the capture keeps working after an upgrade and the
old samples are not lost.

**Where the numbers come from.**  The public endpoint
`GET /trade-api/v2/markets/{ticker}/orderbook` needs no API key and answers
with `orderbook_fp`: `yes_dollars` and `no_dollars`, each a list of
`[price_dollars, count_fp]`, both **bids**, ascending, the best one last
(see the [Kalshi order book docs](https://docs.kalshi.com/getting_started/orderbook_responses)
and [the fixed point representation](https://docs.kalshi.com/getting_started/fixed_point_migration)).
A book has no asks: the ask of one side is the bid of the other, so a YES ask
of 45 ¢ is a NO bid of 55 ¢.  A long YES is sold into the YES bid, so the
size of the **YES bid** decides whether the exit was fillable; a long YES is
bought from the YES ask, whose liquidity is the NO bid.  The prices and the
sizes are parsed with `Decimal`, never with `float`.

**It never gets in the way of an alert.**  The capture runs as a background
task with a 5 s timeout *after* the alert was sent and the journal row was
written.  A timeout, a 429 or a broken book means no sample - never a delayed
alert and never a lost journal row.

**How a sample is matched to an alert.**  Because the capture happens *after*
the alert, the sample of an alert lies a little *later* than the alert itself.
The reader therefore looks **forward**: the entry sample of an alert is the
first entry sample of that ticker at or after the alert (within **60
seconds**), and the exit sample is the first exit sample of that ticker at
or after the entry sample (within 2 hours, and never past the expiry of the
contract that the row says the position had - ``minutes_left``).  A ticker
that is alerted twice has two entries and two exits, and the second alert
does not take the entry of the first.  When there is no sample in the
window the answer is "no depth" - the sample of an earlier alert of the
same ticker is a different book and is never borrowed.

One edge is left open on purpose: if the *same* ticker is alerted again
less than a minute after an alert, the entry sample of that later alert can
still fall into the 60 second window of the first one.  The window is kept
short so that a missing capture cannot reach far, but a book captured in
that second belongs to one of the two alerts and the journal does not say
which.  Only a contract that was sold at its take profit has an exit to
fill: a contract that was settled at the expiry was never sold into a book,
so no exit sample is looked up for it.

**A book of a live market, without the bot.**  `scripts/probe_depth.py` picks
an open market, reads its book, prints the top of both sides and writes one
sample in the format of the sidecar.  It only reads:

```powershell
$env:KALSHI_PROXY="http://127.0.0.1:1080"   # only needed on a blocked network
.\.venv\Scripts\python.exe scripts\probe_depth.py
```

**It is off by default in the code.**  Turn it on with

```yaml
depth:
  enabled: true
  csv: logs/depth.csv
```

and restart the bot.  Until then the file does not exist and the capture does
not happen.  **The shipped config has it on since 2026-12-17** - the Windows
bot was restarted with it at 11:40, the mac13 bot still runs the old
configuration until it is deployed.

**The reconciliation reads it back.**  With the sidecar in place the
reconciliation gains eight columns *at the end* of its output
(`depth_entry_recorded`, `depth_entry_price_cents`, `depth_entry_size`,
`depth_exit_recorded`, `depth_exit_price_cents`, `depth_exit_size`,
`depth_fill_verdict`, `depth_fill_note`), and `depth_verified` turns into
`yes` only when the depth says the exit was fillable:

```powershell
.\.venv\Scripts\python.exe -m k15m.reconcile --logbook logs\alerts.csv --depth-file logs\depth.csv
```

The verdict is `fillable`, `not_fillable` or `unknown` - `unknown` for every
alert that was fired before the capture existed.  **P0-1 is still open**: the
alerts of the past have no depth, and the take profit is still booked from the
target price rather than from the book.

The read-only guard is not weakened by this: `GET /markets/{ticker}/orderbook`
is the one path that was let through, every order, portfolio and cancel
endpoint is still refused (`k15m/kalshi.py::_assert_read_only`), and the tests
check both.

---

### 7.10 The risk limits and the numbers they were given (`risk`)

The risk layer decides **what may be advised** - it never sends an order.
The engine consults it *before* the alert goes out and before the journal row
is written, so a blocked alert leaves no trace in the journal either.

The limits were decided on 2026-12-17 from the recorded journal: **366 closed
alerts over 6 trading days** (2026-12-12 … 2026-12-17), with the daily P/L
−59c / −241c / +83c / +325c / +507c / +137c and the worst day −241c.

| key | shipped value | what the sample says |
|---|---|---|
| `risk.max_trade_cents` | **40** | the biggest entry of the sample was 40c, so it blocked nothing (35c would have blocked 19 alerts, 30c 49) |
| `risk.max_open_exposure_cents` | **40** | 30c / 40c / 60c all blocked nothing; 20c would have blocked 2 alerts |
| `risk.max_total_exposure_cents` | **100** | the peak open exposure of the sample was 88c, so it blocked nothing (80c would have blocked 2) |
| `risk.max_daily_loss_cents` | **150** | blocked 47 alerts whose own P/L was −71c and narrowed the worst day from −241c to −170c |
| `risk.max_daily_alerts` | **100** | the busiest day had 91 alerts, so it blocked nothing; a cap of 80 would have blocked 17 alerts that went on to win +175c |
| `risk.contracts_per_alert` | 1 | the paper model of the bot: one contract per alert |

Replaying the whole journal with the shipped configuration:

```powershell
.\.venv\Scripts\python.exe -m k15m.risk --logbook logs\alerts.csv --config config.yaml
```

gives 366 alerts, 319 advised and **47 blocked - all by the daily breaker, all
of them on 2026-12-13**.  Not one alert was blocked by the three size limits:
on this sample they are insurance, not a brake.

**These numbers are in-sample.**  They describe those six days; they are not a
claim about the next one.  The sample clears the bar of a threshold change
(30 closed alerts and 3 trading days), but six days of one kind of market is
not a regime - they should be revisited when the journal has grown.

**The day can still end below the limit.**  The breaker trips when the
realized P/L of the day is at or below −150c, and the alert that trips it is
still open and can lose more (the worst single trade of the sample was
−37c).  That is where the −170c of 2026-12-13 comes from.

**The realized P/L of a day is booked on the day of the alert**, not on the
day the contract closed - the journal has no close timestamp, and after a
restart the day of the alert is the only one that is still known.  The live
path, the seeding after a restart and the offline replay all use that rule.

**The limits count per machine.**  The Windows bot and the mac13 bot each keep
their own counters, so together they may advise more than the limit allows.

**A restart does not reset the day.**  Every live start archives the journal
(see 7.4), so the rows of the day are no longer in the live file when the new
process seeds its risk book - the daily loss and the daily alert count would
start at zero and the breaker would be useless.  The archived rows are
therefore read back and counted: the realized P/L of the day, the number of
alerts and the window counter carry over.  The rows of the archive are
**not** booked as open exposure - the archive took them away from the bot and
the bot will never settle them, so booking their stake would be a phantom
exposure that blocks new alerts for a position nobody holds.  The rows of the
*live* journal are booked as they always were.

---

### 7.11 Three things that keep two machines and a busy afternoon alive (P1)

The bot reads the same markets from two machines and shares one rate limit
with whoever else sits behind the same exit IP.  Three things were hardened
for that.

**A rate limited read waits instead of giving up (P1-2).**  When Kalshi
answers `429 Too Many Requests`, the client used to log a line and return
nothing - the read was simply lost.  Now it waits and asks again:

* the `Retry-After` of the server is honoured - as a number of seconds
  (`"5"`) and as an HTTP date (`"Wed, 21 Oct 2015 07:28:00 GMT"`);
* when the server says nothing, the wait grows exponentially (1 s, 2 s, 4 s);
* a single wait is never longer than 20 s and the total *waiting* time of
  one request (the sum of the sleeps between the attempts) never passes
  45 s - a busy afternoon slows the reads down, it does not block the alert
  loop; the network time of the attempts themselves is on top of that;
* after three retries the read gives up, exactly as before.

The wait is a plain `asyncio.sleep`, so a shutdown cancels it at once.

**The raw recording is rotated by size (P1-5).**  `logs/session.jsonl` grew
without a limit - the mac13 box reached 362 MB in a few days.  It is now
rotated when it passes `logging.record_max_mb` (64 MB): the live file is
moved aside to `logs/session.jsonl.<YYYYmmdd-HHMMSS>` and a new one is
started.  `logging.record_backups` (default 3) of the rotated segments are
kept next to the live file - **older ones are deleted** - and the replay
reads all of them together, in the order they were written.  A replay of a
rotated recording therefore sees the whole session that is still on disk,
not only its newest part; the segments beyond the third are gone.

**The machine says who it is (P1-6).**  Both boxes fire the same signal, so
the trader has to know which one an alert came from.  The journal has no
column for that (its format is fixed at 21 columns), so the identity is
written **into the notes column, appended at the end** - the reason of the
alert stays in front, where the settlement and the report read it - and into
the alert text as `Node: <name>`.

The name comes from, in this order:

1. the environment variable `K15M_NODE_ID` - the way to name a machine
   without touching the shared `config.yaml`;
2. `node.id` in the configuration, for a machine that runs with its own
   config file;
3. the hostname of the machine, shortened and hashed (`mac-13-a1b2c3`).

The hostname is the default on purpose: `config.yaml` is shared, so an
identity written down in it would give both machines the same name.

To stop the second box from doubling every signal, set
`node.alert_enabled: false` in **its own** configuration: that machine keeps
recording and measuring, but sends no alert.  The limits of 7.10 count per
machine, so the two boxes may together advise more than one machine would.

**The standard error of the process is rotated (P1-5).**  Under launchd the
standard error goes into a file that launchd never rotates - on the mac13 box
it was 22.2 MB and growing on 2026-12-19.  The bot now writes it into a file
of its own (`logging.stderr_file`, default `logs/bot.stderr.log`) and rotates
it by size (`logging.stderr_max_mb`, 5 MB; `logging.stderr_backups`, 3).  The
file that is already there is **moved aside, never truncated**, and a run in a
terminal keeps its console: the switch only applies when the standard error is
not a terminal.  `deploy/setup_macos.sh` installs the launchd job that goes
with it (`deploy/com.openroc.kalshi-bot.plist`) and moves the old
`logs/bot.stderr.log` to `logs/bot.stderr.log.pre-<stamp>` before the first
start.

**The second box stays quiet for the same contract (P1-6).**  Both boxes watch
the same nine assets, so both of them can reach the same contract in the same
quarter hour.  The claim is made **per contract**: the first box that claims
it sends the alert, the other one stays quiet for the life of the claim
(`dedup.ttl_s`, 900 s - a contract lives for 15 minutes).

* it is **off by default** (`dedup.enabled: false`): a bot that runs alone
  behaves exactly as before;
* it **fails open**: a shared place that cannot be reached or written never
  silences a signal - the alert goes through.  (A claim that is *busy* is not a
  failure: somebody is claiming that very contract, and that is what "stay
  quiet" means.);
* two backends: `file` - the shared place is a directory this machine can
  write (the box that owns it); `ssh` - the shared place lives on the other
  box and the remote script `scripts/claim_alert.py` makes the atomic claim
  there (`dedup.host`, `dedup.remote_cwd`, `dedup.script`, `dedup.python`);
* a configuration that asks for a de-duplication it cannot build (no
  directory, no host) logs a warning and stays off - it never stops the bot.

What is only true on one machine - its name, the shared directory - does not
belong in the shared `config.yaml`.  A file **`config.local.yaml`** next to it
is merged on top when it exists (it is in `.gitignore` and stays on the
machine):

```yaml
# config.local.yaml on the mac13 box
node:
  id: "mac-13"
dedup:
  enabled: true
  backend: "file"
  directory: "/Users/roc/code/kalshi-alerts/state/dedup"
```

```yaml
# config.local.yaml on the Windows box - the same directory, reached by ssh
node:
  id: "win-box"
dedup:
  enabled: true
  backend: "ssh"
  host: "roc@mac13"
  remote_cwd: "/Users/roc/code/kalshi-alerts"
  directory: "/Users/roc/code/kalshi-alerts/state/dedup"
  script: "scripts/claim_alert.py"
  python: ".venv/bin/python"
```

Without that file nothing changes - the bot behaves exactly as it did.

### 7.12 The rules of the exchange (P2-1)

Kalshi does not settle a 15-minute contract against the price the bot happens
to see.  Three rules of the exchange decide how such a contract ends, and they
are written down now in `k15m/settlement.py` - pure functions, no network:

1. **The official reference price.**  The crypto series settle against the
   *CF Benchmarks RTI*: the simple average of the sixty one-second prices of
   the last minute before the close, rounded to two decimals.  The metal
   series settle against the close of the one-minute *Pyth metal index*
   candlestick at the open of the window (`Metal.Index.1OZGOLD/USD` for gold,
   `Metal.Index.SILVER/USD` for silver).
2. **The book closes at the close.**  Orders are not accepted any more, and an
   order that is placed in the last minutes before the close can be rejected
   with `MARKET_INACTIVE`.
3. **The settlement takes seconds, not minutes.**  Measured on the
   2026-12-17 contracts: `settlement_ts = close + 7 s` for the crypto series
   and `close + 22 s` for the metal series.  `expected_expiration_time =
   close + 5 min` is only the deadline Kalshi gives itself, not the rule.

What the bot does with them:

* **The close guard** (`settlement.min_minutes_left`, `2` in the shipped
  config): no new alert is advised with less than that many minutes left on
  the contract, because an entry that close to the expiry is asymmetric - the
  fill risk and the settlement risk do not match.  The reason lands in the
  watch note of the asset, so *"why did it not alert?"* shows
  `MARKET_INACTIVE`.
  **Honest note: with the shipped config this guard cuts nothing today** - the
  dip setup already needs 4 minutes left, and a test freezes that fact down.
  It is the exchange-level guard for a setup that is loosened later, not a
  filter that is already at work.
* **The exit reminder** now says when the exit cannot be promised: close to
  the expiry the same `MARKET_INACTIVE` rule can reject the closing order, so
  the advisory says that holding to expiry is the safer choice.
* **The window alignment.**  `risk.alert_window_s` has to be a whole number
  of contract windows (900 s in the shipped config; with 900 s every quota
  bucket is exactly one contract), otherwise the per-window alert quota does
  not line up with the contract quarters (`:00 / :15 / :30 / :45`).  The bot
  warns at startup when it does not; it does not change the behaviour.
* **The official settlement - on since 2026-12-19**
  (`settlement.use_official_result`): with the switch on, a live alert waits
  for Kalshi to finalize the market and books *Kalshi's* verdict instead of
  the bot's own reading of the price at the close.  Until the market is
  finalized the alert stays open and no row is written; after
  `settlement.official_grace_s` (120 s) the bot falls back to its own price and
  says so in the notes.  The official price travels into the notes column as
  `official reference 45055.84 (CF Benchmarks RTI)` - the journal keeps its 21
  columns.  A series the bot does not know (SPX, WTI, copper) gets no
  benchmark name at all: the note says `Kalshi official settlement` instead of
  the benchmark of another series.

  The switch reads **Kalshi's own result** from the public endpoint
  `GET /markets/{ticker}` - no API key is needed for it.  The row says where
  its verdict came from: `src=official` when the exchange finalized the
  market, `src=bot` when the bot had to fall back to its own reading, and
  `src=tp_exit` when the take-profit rule closed the contract before that.
  **This changes the booking basis of the live journal**: the P/L of a run is
  no longer the bot's own reading, and the rows of the past are not touched.

What this does **not** close:

* the raw CF Benchmarks RTI is served by Kalshi itself - the websocket channel
  `cfbenchmarks_value` publishes the sixty one-second prices and, in the final
  minute before a close, the average over that minute.  It needs the Kalshi key
  of the account and an entitlement for the CF passthrough; the client for it
  exists (see 7.13) but is off by default and was never run against a live
  feed.  What the bot can read without any of that is Kalshi's own
  `expiration_value`, the price the contract was settled against, which is
  published with the finalized market;
* the official metal index needs the paid Pyth feed ($1,000 a month, the first
  seven days free).  The bot watches the spot feeds (`Metal.XAU/USD` /
  `Metal.XAG/USD`); the basis gap of 0.36 % - 1.70 % against the official index
  cannot be removed from this side;
* **P0-2 is not closed by this.**  The switch is **on** in the shipped config
  since 2026-12-19, so a **new** live row is booked from Kalshi's own verdict
  (`src=official`).  The rows of the past are **not** touched: the baseline
  (86 alerts) and the day of 2026-12-16 (51 alerts) were booked from the bot's
  own reading and have not been re-booked against the official settlement yet,
  so the old statistics keep their old meaning.
* **What was measured on 2026-12-19.**  All 1800 markets of the nine
  15-minute series were asked for their status: the 1173 contracts whose
  close had passed were **all** `finalized` by Kalshi - not one of them
  "expired but not finalized".  The wait-and-fall-back path therefore could
  not be observed in the field; it is covered by the unit tests
  (`tests/test_p2_settlement.py`), not by a live row.

---

### 7.13 The official reference sources (P2-2)

Kalshi serves the official sources itself, so the **same key** that signs the
REST calls opens the websocket channels - there is no second account to set
up.  What is behind the three doors is what decides the series:

| source | what it publishes | how it is read | the door |
|---|---|---|---|
| CF Benchmarks websocket | the index value, the trailing 60 s mean (`avg_60s_data`) and - **only in the last minute before a close** - the average over that minute (`last_60s_windowed_average_15min`) | channel `cfbenchmarks_value` (`cfbenchmarks_value_5hz` carries only BTC/ETH/SOL/XRP/DOGE) | the Kalshi key of the account |
| CF Benchmarks REST passthrough | the same values, one request at a time | `GET /trade-api/v2/cfbenchmarks/values?id=BRTI` - the signature covers the path without the query string, and **every request costs 50 read tokens** | the Kalshi key **and** an entitlement for the passthrough |
| Pyth websocket | the value of the underlying in its quoted unit (`value_usd`) | channel `pyth_value`, e.g. `Metal.Index.1OZGOLD/USD` | **$1,000 a month** (the first seven days are free) |

Two facts of the protocol are worth knowing, because they decide what a
reading may be used for:

* the websocket handshake needs **signed headers even for the public
  channels** (`KALSHI-ACCESS-KEY` / `-SIGNATURE` / `-TIMESTAMP`, the signature
  covers `{timestamp_ms}GET/trade-api/ws/v2`).  A key without market data
  permissions is enough - this bot never needs write permissions;
* the crypto series settle against the CF Benchmarks RTI, which is the average
  over the last minute before the close.  That is the one field the client
  labels as a *settlement basis*.  The trailing mean and every Pyth tick are
  only **observations**: the Pyth feed does not say when the exchange takes
  its candle close, so a tick must never be presented as the settlement price.

What the bot does with a reading (`k15m/official.py`, `official.enabled`):

* **off by default.**  With the switch off the client opens no socket, sends
  no request, does not even look up an index id - and the journal is byte for
  byte what it was;
* the transport is chosen **per asset** (`official.transports`), because one
  global switch could only ever serve one family: the crypto series live in the
  CF feed, the metal series in the Pyth feed, and a series the bot does not
  know gets no feed of another series;
* the reading travels into the **notes** column of the journal as text
  (`official source observation 2651.50000000 (Pyth Metal.Index.1OZGOLD/USD)`),
  so the journal keeps its 21 columns and the digits of the source are not
  rounded on the way;
* it decides **nothing**: no outcome, no P/L, no alert.  The verdict stays the
  one of Kalshi.  The note is written even when the bot books its own reading
  of the price - that is where the gap between the two becomes visible;
* a reading only counts while it is **current**: the settlement basis of the
  quarter that is over is never used as the basis of the current one, and an
  observation older than `official.max_age_s` (900 s) says nothing about the
  contract that is running now.  A stale number is worse than no number.

The REST passthrough does not document the shape of its payload, so the
parser recognizes the few known shapes and gives up on anything else: an
unknown document is not searched for a number that looks plausible - a wrong
reference is worse than no reference.

**What is still missing** (and why P0-2 stays open): the three doors above
(the user's Kalshi key, the CF entitlement, the paid Pyth feed) and - above
all - a run against a live feed.  The client has never read a live
`cfbenchmarks_value` or `pyth_value` message, so nothing about it is proven
in production.

**What a machine is missing right now (P2-2).**  `scripts/diagnose_sources.py`
answers that question without asking for anything and without printing a
secret:

```powershell
.\.venv\Scripts\python.exe scripts\diagnose_sources.py --config config.yaml
```

It reports, for every key the bot can use, **whether it is set and how long it
is** - never the value - and it lists the switches of the configuration that
decide what the bot does with the sources.  It exits with `1` when something
is missing, so a health check can use it.  `--probe` additionally asks the
public Kalshi endpoint for one market (`--ticker`), which needs no key.

---

## 8. Run it 24/7 on a VPS

Pick one of the three hosts below – all of them run Ubuntu 24.04 and the
same `systemd` service. The code is identical; only the price differs.

### 8.1 DigitalOcean (recommended – $6/month)

1. Create an account, then *Create → Droplets → Ubuntu 24.04 LTS → Basic → $6/mo
   (1 GB RAM, 1 vCPU, 25 GB SSD, 1 TB transfer)* → pick a region close to
   you → add your SSH key → create.
2. SSH in: `ssh root@<droplet-ip>` (or your user).
3. Run the setup script:

   ```bash
   git clone <your-repo> kalshi15m-alerts   # or copy the files over
   cd kalshi15m-alerts
   bash deploy/setup_ubuntu.sh
   ```

4. Edit `.env` (`nano .env`), then start it:

   ```bash
   sudo systemctl start k15m
   sudo journalctl -u k15m -f
   ```

### 8.2 AWS Lightsail (from $5/month)

1. AWS console → *Lightsail* → *Create instance* → *Linux/Unix* → *Ubuntu 24.04
   LTS* → plan **$5/mo** (512 MB – fine for this bot) or **$7/mo** (1 GB,
   recommended) → choose a region → *Create instance*.
2. Connect with the browser-based SSH client or `ssh -i <key> ubuntu@<ip>`.
3. Same three commands as above (`git clone` / `bash deploy/setup_ubuntu.sh` /
   `systemctl start k15m`).
4. In *Lightsail → Networking*, keep the firewall closed – the bot only makes
   outbound connections. If you want the browser dashboard, open TCP 8080.

### 8.3 Railway (from ~$5/month + usage)

1. Railway → *New Project → Deploy from GitHub repo* → pick the repo.
2. *Settings → Deploy* → **Start command**: `python -m k15m.main --mode live`
   (Railway's Python builder installs `requirements.txt` automatically).
3. *Variables* → add `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `PYTH_API_KEY`
   (+ optional Kalshi key).
4. Add a **volume** mounted at `/data` and set `--data-dir /data
   --logbook /data/logs/alerts.csv` in the start command so the journal
   survives redeploys.
5. Railway's default sleep behaviour will pause the bot – on the Hobby plan
   set *Healthcheck* / disable sleep, or move to a VPS for a genuinely 24/7
   service.

### 8.4 What "always on" means

* `systemd` with `Restart=always` restarts the bot after a crash or a
  reboot (`sudo systemctl enable k15m`).
* Logs: `logs/bot.log` and `sudo journalctl -u k15m -f`.
* Update the code with `git pull && sudo systemctl restart k15m`.

---

## 9. Add-on 1 – economic news filter (quoted separately)

**Included in the code, disabled by default.** `config.yaml → news_calendar`.

* **Provider:** ForexFactory weekly calendar JSON
  (`https://nfs.faireconomy.media/ff_calendar_thisweek.json`) – free, no API
  key, no account.
* **Behaviour:** pauses (or flags) alerts within `buffer_minutes` (default 15)
  of high-impact USD events (CPI, FOMC, Nonfarm Payrolls, ISM, PMI, PPI…).
* **Cost: $0/month.** Optional: Trading Economics API ($49/mo) or Econoday
  (≈ $60/mo) if you want a guaranteed, higher-quality feed.

## 10. Add-on 2 – COMEX gold/silver futures feed (quoted separately)

**Provider options**

| Provider | Data | Cost |
|---|---|---|
| **Stooq CSV** (default in code, `gc.f` / `si.f`) | COMEX gold/silver futures, daily close, ~15 min delayed | **$0/month** |
| **Databento – CME Standard** | live CME/COMEX trades & quotes, full history | **$199/month** (personal); Plus $1,750/mo; Unlimited $4,500/mo; usage-based history from ~$0.50/GB; $125 new-user credits |
| **Barchart** | COMEX real-time | ≈ $99–$149/month |

**How it is used:** `config.yaml → comex`. With `require_agreement: true` an
alert is only sent when the futures move confirms the signal (e.g. the futures
also sold off before a dip-reversal BUY-YES alert). `DATABENTO_API_KEY` in
`.env` is only needed if you switch the provider to Databento.

**Recommendation:** start with the free Stooq cross-check; move to Databento
Standard ($199/mo) only if you decide the intraday futures signal is worth
a paid feed. I would not buy it before the bot has run for a few weeks.

---

## 11. Commercial terms

**Fixed price, two milestones**

| Milestone | Content | Price |
|---|---|---|
| **M1** | Live Pyth + Kalshi feeds, automatic contract rollover, Setup A (Dip Reversal) working, Telegram alert format, take-profit follow-up, health checks, CSV journal, `.env` + `config.yaml` | **$600** |
| **M2** | Setups B & C, all three filters, full Telegram control set (`/status`, `/toggle`, `/set`, `/pause`, `/resume`), paper/replay mode, multi-asset support, full hosting documentation + handover session | **$900** |
| **Total** | | **$1,500** |

**Deployment on your server (quoted separately):** **$150 one-off** –
server provisioning, `systemd` service, log rotation, first-day monitoring of
the live feeds and a tuning pass of the thresholds with you against real
market data. Provider hosting is billed directly by the provider
(DigitalOcean $6/mo recommended, Lightsail $5–7/mo, Railway $5/mo + usage)
and is *not* included in the $150.

Optional extras, priced on request: Databento COMEX live feed integration
($200 labour + $199/mo provider), Trading Economics calendar upgrade
($100 labour + $49/mo provider), a browser dashboard, additional 15-minute
series (BTC/WTI/SPX) beyond the two metals ($80 each).

Payment: 50 % with M1, 50 % with M2. You own the code from the first
milestone (this repository is yours; the licence is yours to choose).

---

## 12. Troubleshooting

| Symptom | Fix |
|---|---|
| No alerts at all | `python -m k15m.main --mode probe` – are the feeds returning data? Check `PYTH_API_KEY`. |
| "no price data received yet (no PYTH_API_KEY configured …)" | The feed has no credentials. A free key: <https://app.pyth.com>. |
| "Not entitled: feed 3153 (… ["pyth-indices"])" | The key is valid but the metal *index* feed is gated. Use the spot feeds (`Metal.XAU/USD` / `Metal.XAG/USD`) as shipped, or get the `pyth-indices` entitlement. See "Pyth feed entitlements". |
| "feed 346 (Metal.XAU/USD) is not entitled for this API key" | The configured feed is not covered by your key – switch `pyth.symbol` to a feed you can read (see the table above). |
| "no contract data from Kalshi (TimeoutError())" | The Kalshi API is unreachable from this machine (or the series ticker is wrong). Run `python scripts/probe_kalshi.py`. |
| "Kalshi websocket needs API key headers …" | Optional. Without a Kalshi key the bot polls the REST API every 3 s instead of the ~50 ms websocket. Only the speed changes. |
| "no price update for Ns" | The Pyth feed is stale – check the key and the network. Alerts are suppressed while stale. || Kalshi websocket not connecting | Needs `KALSHI_API_KEY_ID` + `KALSHI_PRIVATE_KEY`; without them the bot falls back to REST polling (3 s). |
| "no price update for 359s" right after a restart | Older versions read the price file of the previous run as live data. Current versions ignore restored ticks and stay quiet for `pyth.startup_grace_s` (60 s). If it persists, the feed really is dead. |
| Kalshi returns 0 markets | The series ticker may be wrong, or the network blocks `external-api.kalshi.com`. Run `python scripts/probe_kalshi.py` and paste the output. |
| Wrong price scale (1000× off) | The Pyth exponent was not resolved – check `pyth.symbol` in `config.yaml` against <https://pyth.dourolabs.app/v1/symbols>. |
| No Telegram messages | `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` in `.env`; the bot logs "no PYTH_API_KEY configured" style warnings at startup. |
| Alerts arrive but nothing happens | The bot only alerts – it never places trades. You place the trades yourself. |
| The process keeps a lot of memory after days of running | Every asset keeps at most 500,000 price ticks in memory (`PriceSeries(maxlen=...)`); older ticks are dropped. A tick that arrives out of order rebuilds that buffer, and the rebuild used to lose the limit - it is re-applied now (`k15m/indicators.py`), with a regression test that fails without the fix. |

---

## 13. Project layout

```
k15m/
  config.py         config.yaml + runtime overrides
  settings_store.py data/settings.json (persisted Telegram changes)
  indicators.py     returns, EMA, trend, correlation
  pyth.py           Pyth Lazer WS / Hermes REST client (read only)
  kalshi.py         Kalshi REST + WS client, read-only guard, rollover
  setups.py         Setups A / B / C (pure functions)
  filters.py        trend / correlation / DXY filters
  macro.py          DXY, economic calendar, COMEX
  engine.py         the decision loop, cooldowns, TP tracking, journal
  replay.py         recorder, replay driver, synthetic demo session
  telegram.py       Bot API send + long-poll commands
  logbook.py        CSV journal
  report.py         read-only P/L report over the journal
  setup_stats.py    per-setup statistics + the sample gate (n >= 30, days >= 3)
  fees.py           the official Kalshi fee model (taker/maker, buy/sell, Decimal)
  risk.py           the risk limits (per trade, exposure, daily loss) - off without a number, on in the shipped config
  provenance.py     where a row's verdict came from (model fill / official settlement)
  readiness.py      the checklist a real-trading bot would have to meet (fails closed)
  reconcile.py      read-only comparison against Kalshi's official results
  tune_dip_tp.py    read-only counterfactual for the dip take profit
  archive.py        splits the journal into eras (old rows -> archive file)
  reclaim.py        re-adopts the alerts a restart left open in the journal
  depth.py          the order book depth sidecar (the fill behind a price)
  node.py           the identity of this machine (P1-6) and the mute switch
  settlement.py     the exchange rules of a 15-minute contract (P2-1): official reference price, close guard, settlement delay
  official.py       the official reference sources (P2-2): CF Benchmarks REST + websocket, Pyth websocket - off by default
  bootstrap.py      environment bootstrap (SSL_CERT_FILE before aiohttp)
  main.py           CLI (live / paper / replay / demo / probe)
scripts/
  probe_kalshi.py   connectivity diagnostics for the server
  probe_pyth.py     raw Pyth Lazer messages / entitlement check
  report_pnl.py     P/L report for any journal CSV
  reconcile_settlements.py  journal vs. Kalshi's official results
  tune_dip_tp.py    re-tune the dip take profit from the journal
  setup_stats.py    per-setup statistics over one or more journals
  archive_journal.py  split the journal into eras (old rows -> archive)
  claim_open_alerts_once.py  settle the alerts a restart left open, without restarting
deploy/
  setup_ubuntu.sh   one-shot Ubuntu VPS setup
  k15m.service      systemd unit
docs/
  live-trading-plan.md  the risk review of 2026-12-16 and what was done about it
tests/              pytest suite
```

Run the tests with `./.venv/bin/python -m pytest -q`.

---

## 14. Before this bot trades money

The bot alerts; it does not trade.  The read-only guard in `k15m/kalshi.py`
refuses the order, the trade, the portfolio, the cancel and the FCM
endpoints, and the test suite checks that it does.

Before that changes, the risk review of 2026-12-16 has to be worked through.
Its result - what is closed, what is still open (three of the five P0 items
are), the fee-corrected numbers of the official settlement, the correction of
the whole-cent reading of the price table, and the checklist a real-trading
bot would have to meet - is in **[docs/live-trading-plan.md](docs/live-trading-plan.md)**.

The short version:

* the P/L of the journal is gross.  With the official fee and Kalshi's own
  settlement, the 86 alerts of the baseline net **−4c** (direct member) or
  **−70c** (non-direct), and the 51 alerts of 2026-12-16 net **+178c** or
  **+139c**.  Both samples are below the gate of 30 closed alerts over 3
  trading days, so neither of them may move a threshold;
* the take profit in the journal is a **model** fill - the order book depth is
  captured in its own sidecar since 2026-12-17, but the take profit is still
  booked from the target price, so whether it would have been filled is not
  measured for the alerts of the past;
* the risk limits exist in `k15m/risk.py` and were given their numbers on
  2026-12-17 (40c / 40c / 100c / 150c / 100, measured in-sample on 366
  closed alerts over 6 trading days - see 7.10);
* `python -m k15m.readiness` is the gate: it lists the ten requirements and
  exits 1 while any of them is open;
* the six P1 items of the same review are **not closed** either: a rate
  limited read now waits instead of giving up, the raw recording is rotated
  by size, and every alert says which machine it came from - the rest waits
  for a sample that is big enough, for the Telegram token and for the
  official settlement of the live alerts (see 7.11 and
  [docs/live-trading-plan.md](docs/live-trading-plan.md));
* the two P2 items are **not closed** either: the exchange rules of the
  15-minute contract are now written down and guarded against a close
  (see 7.12), and a client for the official reference sources exists and is
  off by default (see 7.13) - but it has never read a live feed, and the
  three doors in front of it (the Kalshi key of the account, the CF
  passthrough entitlement, the paid Pyth feed) are still the user's to open.
