# The layers of `k15m`

Written 2026-12-23, after a dependency audit of the package and a layering
refactor. Every number in this document was measured with the scripts in
`win-analysis/` on that day; nothing here is a projection.

This document does three things:

1. it records what the import graph looked like **before** the refactor and
   what it looks like **now**,
2. it fixes the five layers the package is built in and the two rules that
   keep them in order,
3. it says where each of the 38 modules belongs and what a new module has to
   do to be accepted.

The refactor was behaviour-neutral: the same alerts on the same recorded
session, the same setup fields, the same report. See "Proving that nothing
changed" at the end.

---

## 1. What the audit found

The bot grew from a handful of modules into 34. The imports grew with them.
Extracting the intra-package import graph with `ast` (`win-analysis/dep_graph.py`)
gave this picture of the package at `5b991b2` (the commit that was running
live on mac13 while the refactor was made):

| | before (`5b991b2`) | after |
|---|---|---|
| modules | 34 | 38 |
| import cycles | 0 | 0 |
| highest fan-out | `main` 39, `engine` 36 | `engine` 36, `live` 28 |
| layers crossed upwards | 3 | 0 |

The three upward crossings were the real smell - each one means a lower
module reaching back up into a higher one:

| edge | why it was wrong |
|---|---|
| `risk` (domain) → `report` (app) | a risk module pulled a *report* helper just to read the journal |
| `reclaim` (domain) → `archive` (app) | the reclaim module pulled the *archiver* to get at the same journal reader |
| `pyth` (feed) → `kalshi` (venue) | a price feed imported the venue client, to reuse one HTTP retry helper |

Two more couplings were not layer violations but were still wrong:

* **`alt` → `pyth`.** The Kraken feed imported `PythFeed` from the Pyth
  module. Two independent price sources, one of them defined as a subclass
  of the other, for no reason except that the code had been copied.
* **`main.py` at 1047 lines** did five different jobs: argument parsing, log
  setup, log rotation, the live run, and the replay/demo/report modes.

There was no import cycle anywhere - the package was tangled, not cyclic.
That is good news: a tangle can be untangled by moving edges, without
touching behaviour.

---

## 2. The layers

The package is five layers. A module may import modules of **its own layer or
any layer below it**, and nothing above:

```
  L4  app        engine, main, cli, live, report, telegram, readiness,
                 reconcile, setup_stats, archive, logrotate, replay,
                 tune_dip_tp, tune_fade_tp
                 |
  L3  domain     setups, filters, risk, depth, fees, reclaim, logbook,
                 settings_store, config, node, dedup, provenance, macro
                 |
  L2  venue      kalshi, settlement, official
                 |
  L1  feed       feed, pyth, alt
                 |
  L0  core       primitives, indicators, bootstrap
```

Two rules, both enforced by `tests/test_layering.py` on every test run:

* **No upward import.** An app module may use the domain; the domain must
  never reach back up into the app layer.
* **L0 stands alone.** A layer-0 module must not import *any* other module
  of the package. The bottom of the graph stays a bottom, so `primitives`
  can be used by everything without ever depending on anything.

The test reads the imports out of the source with `ast`, so it sees them as
they are written - a local import inside a function counts as well. It also
refuses to let the package grow sideways: **a new module without a layer
fails the test**, so it cannot be added and forgotten.

The rules are checked against the layer table in the test file itself
(`LAYERS`), so changing a layer is a deliberate edit to that table, visible
in the diff.

---

## 3. Where every module belongs

| layer | module | what it is |
|---|---|---|
| L0 | `primitives` | the shared primitives: timestamp parsing, journal reading, number coercion |
| L0 | `indicators` | EMA and other maths on a price series |
| L0 | `bootstrap` | process bootstrap (paths, environment) |
| L1 | `feed` | `BaseFeed` - the common base of every price feed |
| L1 | `pyth` | the Pyth price feed |
| L1 | `alt` | the Kraken price feed |
| L2 | `kalshi` | the read-only Kalshi HTTP client |
| L2 | `settlement` | settlement source and outcome parsing |
| L2 | `official` | the official reference (CF) client |
| L3 | `setups` | the three setups and their evaluators |
| L3 | `filters` | HTF trend, correlation and DXY filters |
| L3 | `risk` | risk limits, cooldowns, caps |
| L3 | `depth` | order book depth recorder |
| L3 | `fees` | the Kalshi fee schedule |
| L3 | `reclaim` | reclaim/relist handling |
| L3 | `logbook` | the alert journal (append-only CSV) |
| L3 | `settings_store` | persisted settings |
| L3 | `config` | config loading and the setting aliases |
| L3 | `node` | node identity |
| L3 | `dedup` | cross-machine de-duplication |
| L3 | `provenance` | provenance stamping of a row |
| L3 | `macro` | macro context (DXY, calendar) |
| L4 | `engine` | the evaluation engine: candidate → filters → risk → alert |
| L4 | `cli` | argument parsing, logging setup, the demo/replay/report modes |
| L4 | `live` | the live run: feeds, Kalshi stream, Telegram, recorders |
| L4 | `main` | the entry point and the compatibility re-exports |
| L4 | `report` | the journal report |
| L4 | `telegram` | the Telegram client |
| L4 | `readiness` | the readiness preflight |
| L4 | `reconcile` | reconciliation of the journal against the venue |
| L4 | `setup_stats` | the setup statistics |
| L4 | `archive` | the run archive |
| L4 | `logrotate` | log rotation |
| L4 | `replay` | the replay driver |
| L4 | `tune_dip_tp` | the take-profit sweep for the dip setup |
| L4 | `tune_fade_tp` | the take-profit sweep for the fade setup |

---

## 4. What the refactor changed

Four moves, all of them edge moves - no logic was rewritten.

### 4.1 `k15m/primitives.py` (new, L0)

One place for the primitives that used to be copied around:

* `parse_ts` - the **journal** timestamp dialect (naive, `YYYY-MM-DD HH:MM:SS`),
* `parse_api_ts` - the **Kalshi API** dialect (timezone-aware, ISO-8601),
* `row_ts`, `to_float`, `parse_retry_after`,
* `read_journal_rows(path, *, missing_ok=True, ignore_errors=True)` - the
  journal reader that three modules had each written for themselves.

The two timestamp dialects are deliberately **not** merged. They are not the
same thing: the journal rows are local wall-clock, the API rows carry a
timezone. Merging them would have been a silent behaviour change.

The reader keeps two switches so the old differences survive:

| caller | old behaviour | flags now |
|---|---|---|
| `report`, `risk`, `reconcile`, `engine` | unreadable file → empty list | defaults |
| `archive`, `reclaim` | unreadable file → `OSError` | `ignore_errors=False` |
| `tune_dip_tp`, `tune_fade_tp` | missing file → `OSError` | `missing_ok=False, ignore_errors=False` |

`tests/test_primitives.py` locks these differences down, so a later
"simplification" cannot quietly merge them.

### 4.2 `k15m/feed.py` (new, L1)

`BaseFeed` holds what the price feeds always did: the price series, the
history, the staleness clock, the error marking and the stop flag. `PythFeed`
and `AltFeed` are now siblings that both derive from it.

This removed the `alt → pyth` coupling and took 181 lines out of `pyth.py`
(761 → 580). `PriceCallback` is kept as an alias of the base class, so the
existing call sites are unchanged.

### 4.3 `k15m/main.py` split into `main` + `cli` + `live`

| file | lines | job |
|---|---|---|
| `main.py` | 84 | the entry point, plus the compatibility re-exports |
| `cli.py` | 385 | argument parsing, logging setup, log rotation, demo/replay/report modes |
| `live.py` | 670 | the live run: feeds, Kalshi stream, Telegram, recorders |

`main.py` was 1047 lines and did all five of these jobs at once. It is now a
dispatcher. The old names (`_setup_logging`, `build_parser`, `run_live`,
`run_replay`, `run_report`, `run_demo`, `_probe`, `_archive_previous_run`,
`_read_archived_rows`, `_rotate_stale_depth_file`, `_install_stderr_rotation`,
`_make_telegram`, `_chat_ids`, `build_command_handler`, `_log_file_settings`,
`_stderr_rotation_settings`, `_resolve_mode`) are **re-exported from
`k15m.main`**, so every existing import and every command line keeps
working.

### 4.4 The three upward crossings

* `risk → report` and `reclaim → archive`: both now use
  `primitives.read_journal_rows` instead of reaching into the app layer.
* `pyth → kalshi`: the HTTP retry helper moved down into `primitives` as
  `parse_retry_after`; `kalshi` re-exports it, so the old import path still
  works.

`engine.py` no longer imports `report` either (it used
`report.parse_ts` / `report.read_rows`); it uses `primitives` directly.

---

## 5. Rules for new code

* **A new module must be given a layer.** Add it to `LAYERS` in
  `tests/test_layering.py` in the same commit that adds the file. The test
  fails otherwise - that is the point.
* **Import downwards only.** If you need something from a higher layer, the
  thing you want is probably in a lower layer already; if it really is not,
  move it down rather than importing it up.
* **Put a shared primitive in `primitives.py`,** not in the module that
  happened to need it first. That is how the journal reader and the
  timestamp parsers stopped being copies.
* **`main.py` is not the place for new code.** New mode → `cli.py`; new
  live-run behaviour → `live.py`. `main.py` only dispatches and re-exports.

---

## 6. How to check it

```bash
python -m pytest tests/test_layering.py -q     # the layer rules
python -m pytest tests/test_primitives.py -q    # the shared primitives
```

The same numbers can be reproduced from outside the repository:

```bash
python win-analysis/dep_graph.py  <repo>/k15m   # the import graph, fan-in/out, cycles
python win-analysis/layer_check.py <repo>/k15m  # every edge with its layer, and the violations
```

Current state: 38 modules, 0 cycles, 0 upward crossings.

---

## 7. Proving that nothing changed

The refactor had to be invisible to the running bot, so it was checked five
ways:

1. **The test suite** - 749 tests pass (692 before the refactor, plus the 41
   layer tests and the 16 primitive tests).
2. **The setup fields** - every field of every setup, produced by the old
   code and by the new code on the same recorded session: 270 fields,
   `IDENTICAL`.
3. **The replay** - the same recorded sessions replayed with the old code
   (`5b991b2`) and with the new code (`5b1361b`) produce byte-identical
   journals.  Two windows of 150 000 recorded lines each were replayed on
   mac13, in two clean worktrees (one per commit), never touching the
   running bot:

   | window | recording | lines | alerts | journal sha256 (both sides) |
   |---|---|---|---|---|
   | A | `logs/session.jsonl.20261222-130658` (Dec 21 13:22 → Dec 22 13:06) | 150 000 | 25 | `1ab2818d…14a71480` |
   | B | `logs/session.jsonl` (Dec 22 13:06 → Dec 23 09:40) | 150 000 | 25 | `8b777a67…7966d03d` |

   `cmp` reports the two journals of each window to be identical, byte for
   byte.  The bot log of each window is identical as well once the
   `HH:MM:SS` prefix is stripped (the two processes started one second
   apart); the only other difference is the name of the output file in the
   last stdout line.

   The baseline `5b991b2` is the commit that was HEAD on mac13; it differs
   from the commit the live process is running (`a9c5d90`) only in a
   wording fix in the report, which does not touch a replay.
4. **The report** - `--mode report` on the live mac13 journal (132 alerts)
   produces the same 163 lines with the old code and with the new code.
5. **The entry points** - `python -m k15m.main --help`,
   `python -m k15m --help`, the demo/replay/report modes and all 18
   compatibility names listed in 4.3 (`from k15m.main import ...`) work.
   The moved `parse_ts` was compared with the old `report.parse_ts` on the
   edge cases (`0`, `0.0`, `""`, `"   "`, `None`, a broken string, a
   journal timestamp, an epoch as int and as string): same answer in every
   case.

The live process on mac13 was **not** restarted during the refactor: it kept
running the old code (`a9c5d90`) throughout, and the refactored code was
only exercised in replays and in the test suite.

---

## 8. What was deliberately left alone

* **`kalshi.py`'s read-only guard** (`_assert_read_only` and
  `FORBIDDEN_PATH_FRAGMENTS`) is untouched. The bot still has no order code
  path.
* **No threshold was changed.** The setup parameters are byte-for-byte the
  same as before the refactor; only the module layout moved.
* **`engine.py` is still a 2000-line module** with a fan-out of 36. It is
  the biggest remaining tangle, but splitting it touches the evaluation
  logic itself, and that is not a behaviour-neutral move. It is the obvious
  next candidate - and it deserves its own change, with its own proof.
* **`main.py` still re-exports the old names,** so the compatibility surface
  is wider than it strictly needs to be. It was kept on purpose: the entry
  point is used by the launchd job, by the scripts in `scripts/` and by
  anyone who typed `python -m k15m.main`.
