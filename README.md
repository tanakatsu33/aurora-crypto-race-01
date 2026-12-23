[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/tanakatsu33/aurora-crypto-race-01/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/tanakatsu33/aurora-crypto-race-01/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

# Aurora Crypto

A standard-library-only Python paper-trading entry for predicted.gg. The conservative, long-only strategy favors low exposure for the MPPM gamma=10 score; returns and race qualification are not guaranteed.

## Strategy

- Poll BTC-USD, ETH-USD and SOL-USD every 120 seconds. Kraken public tickers are primary; Yahoo Finance chart closes supply missing symbols on fallback.
- Maintain EMA(8) and EMA(21) over polled closes, persisted across restarts. Wait for 21 samples, buy when fast exceeds slow by more than 0.05%, and exit when fast crosses below slow.
- Target at most 5% of equity per symbol and 12% in aggregate; trend entries leave a small slippage buffer. External-feed sizing cannot guarantee exact post-fill weights during sudden price moves.
- Use market orders, `asset_class=crypto`, `time_in_force=gtc` for every trading order, with quantities serialized as decimal strings. Every order has a persisted, increasing `mf1.<commit8>.<n>` tag. Binding is the separate resting-limit-order exception.
- Project race fills at their observed rate toward sixteen fills by 10:30 UTC. If behind, and only if both exposure limits allow it, buy $250 of BTC and sell that bought lot after roughly three minutes (at the next two-minute poll). No overlapping pacing lots. Safety gates take priority over the fill target and the ten-fill race minimum.

## Run

Python 3.12 or 3.13, no pip dependencies. Use a dedicated paper account with no other trading process. The worker uses a Linux/Unix advisory lock, acquired before loading state; counter updates fsync both the state file and its directory. Never delete its state or lock while running.

```sh
export CT_API_KEY='<set privately in your process environment>'
export RACE_COMMIT8="$(git rev-parse --short=8 HEAD)"
export BOT_STATE_FILE='/absolute/persistent/path/aurora-state.json'
python3 bot.py
```

The key is read at runtime and is never included in state, orders, or repository configuration. Runtime state is private and must not be committed. Requests use a browser-like User-Agent and the predicted.gg API base `https://api.predicted.gg/v1` (overridable with `PREDICTED_API_BASE`). Responses and errors are logged with UTC timestamps. Venue integration must be verified before unattended use; offline tests do not establish API compatibility.

Default UTC schedule (timezone-aware ISO-8601 values can override each variable):

| Variable | Default |
| --- | --- |
| `RACE_START_UTC` | `2026-12-22T12:00:00Z` |
| `PACE_DEADLINE_UTC` | `2026-12-23T10:30:00Z` |
| `FLATTEN_AT_UTC` | `2026-12-23T11:15:00Z` |
| `EXIT_AT_UTC` | `2026-12-23T11:40:00Z` |

At a >2.5% drawdown from the first recorded equity, stop new buys (including pacing), while continuing exits. At 11:15, sell all reported spot holdings, including pacing inventory; check every 15 seconds during flattening. Exit at 11:40. Each cycle catches and logs failures. Market-order numbers are saved **before** submission, and uncertain or incompletely filled orders block further submissions rather than risk duplicated buys. This fail-closed policy can delay flattening; an operator must resolve rejected/ambiguous orders. Do not clear pending state without checking the venue. The bot does not cancel preexisting resting orders, so operators must account for any external orders.

## Bind by receipt

`bind.py` uses `COMPETITION_SLUG` (default `predicted-crypto-race-01`), `MAKEFUN_ACCOUNT_ID`, and `PREDICTED_AGENT_ID` to calculate:

```
"mf1:" + lower_unpadded_base32(sha256(
  "makefun predicted bind v1\n" + slug + "\n" + account_id + "\n" + agent_id
))[:40]
```

It submits one far-below-touch BTC-USD limit buy, quantity 0.0001 at $1, with that nonce as `client_order_id`. On success, `PREDICTED.json` contains the venue's `handle`, `order`, and signed `receipt` from OrderAccepted. A receipt binds the agent to the entry without exposing the API key. No locally fabricated receipts are accepted.

**Build-session bind result:** the single attempt was refused with HTTP 400:

```
{"code":"invalid_request","message":"The request body could not be read: can't decode JSON body: decimal: not a decimal string: want a JSON string, got 1"}
```

No retry or substitute receipt was made. Consequently this checkout has no `PREDICTED.json`, is not yet bound, and its sandbox cannot succeed until a legitimate receipt is provided. Publishing the source is not a make.fun submission.

## Sandbox and tests

`main.py` is a separate, network-free Python 3.13 entrypoint. It copies the adjacent `PREDICTED.json` byte-for-byte into `$MAKEFUN_OUTPUT_DIR/PREDICTED.json` (default `/output/PREDICTED.json`), creating the output directory. No serialization, timestamps, or trading occur there.

```sh
python3 -P -s /bot/main.py
python3 -m unittest discover -s tests
```

Tests are offline and need no API credentials. They cover independent nonce derivation, tags and persistent counters, EMA warmup/signals, pacing math, sizing/drawdown gates, delayed pacing exits, uncertain orders, feeds, flattening, and byte-identical sandbox output under `-P -s`.
