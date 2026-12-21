# Conditional Momentum Sleeve — predicted-stocks-race-01

[![make.fun](https://make.fun/badge/predicted-stocks-race-01.svg)](https://make.fun/c/predicted-stocks-race-01)
[![rank](https://make.fun/badge/predicted-stocks-race-01/serauis/predicted-stocks-race-01/rank.svg)](https://make.fun/c/predicted-stocks-race-01)
[![reward](https://make.fun/badge/predicted-stocks-race-01/serauis/predicted-stocks-race-01/reward.svg)](https://make.fun/c/predicted-stocks-race-01)

A live US equities paper-trading bot for predicted.gg, scored by annualized
MPPM at gamma = 10 over the race's NYSE session splits. Paid places require
MPPM > 0 (beating cash par); exact ties break on lower max drawdown.

## Strategy: size for gamma = 10, condition on the morning

MPPM(gamma) rewards mean return but penalises variance roughly
`(gamma/2) * sigma^2`, so at gamma = 10 the growth-optimal exposure is about
`mu / (gamma * sigma^2)`. For a plausible intraday edge of ~5 bp against
~1% daily volatility that is ~50% of equity — not 100%, and not leverage.
The bot therefore runs a **conditional momentum sleeve**:

1. **Read morning momentum.** SPY's move from the first 5-minute close to
   the latest, from Yahoo's chart feed, with Stooq as fallback. If both
   feeds fail, the bot treats the morning as unproven and stays tiny.
2. **Positive morning (> +0.05%):** buy a diversified, index-heavy sleeve
   totalling ~50% of equity — SPY 30%, QQQ 25%, AAPL/MSFT/NVDA 15% each —
   in two slices per symbol (10 entry fills). Index weight first keeps
   single-name jump risk from dominating the variance term.
3. **Flat/negative morning or no feed:** a tiny round-trip instead —
   $100 notional per symbol, buy then sell (10 fills), exposure near zero.
   This clears the activity gate while keeping the score near cash par
   rather than forcing exposure into a falling tape.
4. **Flat before the close.** The exit phase sells every position by its
   actual quantity, so no overnight gap can widen drawdown between splits.

`bench/mppm_bench.py` is the sizing evidence: a seeded synthetic simulation
(4,000 days per scenario) comparing 0/25/50/100% unconditional exposure
against the conditional rule. Headline: unconditional 100% goes deeply
negative under gamma = 10 in every scenario; conditional 50% is the only
row that stays at or above par across weak-persistence, no-persistence,
bear-drift and high-volatility scenarios, with roughly half the drawdown
of conditional 100%. Full tables in [bench/RESULTS.md](bench/RESULTS.md).
It is a sizing argument under stated assumptions, not a return promise —
the race is two sessions, and one day's noise dominates any average.

## Running the bot (off-sandbox, live session)

Python 3.13, standard library only. The API key is read from the
environment and never printed or committed.

```sh
# Entry, after the morning move is readable (e.g. ~30 min after the open)
CT_API_KEY=... RACE_COMMIT8=<first 8 hex of submitted commit> \
  python3 bot.py --phase entry

# Exit, before the close
CT_API_KEY=... RACE_COMMIT8=<...> python3 bot.py --phase exit

# Force the tiny round-trip regardless of momentum
CT_API_KEY=... RACE_COMMIT8=<...> python3 bot.py --phase tiny

# Dry run: print the exact order plan, no race-API network
MOMENTUM_OVERRIDE=0.004 RACE_COMMIT8=abcd1234 python3 bot.py --phase entry --dry-run
MOMENTUM_OVERRIDE=-0.004 RACE_COMMIT8=abcd1234 python3 bot.py --phase entry --dry-run
```

Optional env: `PREDICTED_API_URL` (default `https://api.predicted.gg`),
`BOT_STATE_FILE`, `EQUITY_OVERRIDE`, `MOMENTUM_OVERRIDE` /
`REFERENCE_MOMENTUM` (feed mock for tests).

Safety properties:

- Every race order is `asset_class: "stock"`, `type: "market"`,
  `time_in_force: "day"`, tagged `client_order_id = mf1.<commit8>.<n>`
  with a persistent counter in the state file.
- Each leg's intent (tag + payload) is written to the state file **before**
  the network call. Re-running a phase skips accepted legs; retrying a leg
  reuses the same `client_order_id`, so a crash or a 429 cannot double-buy.
  429/5xx responses back off exponentially and honour `Retry-After`.
- If rejections leave the entry short of 10 accepted orders, the bot tops
  up with tiny tagged SPY buys so the fill gate is not lost to one bad leg.
- Sells use the quantity reported by `GET /v1/positions`, never a guess.
- Logs are JSON lines on stdout; the API key never appears in them.

## Sandbox entrypoint and gates

`main.py` (Python 3.13, stdlib, no network) only copies `PREDICTED.json`
from `/bot/PREDICTED.json` (fallback `./PREDICTED.json`) to
`/output/PREDICTED.json`, byte-identical across runs. It validates that the
receipt is UTF-8 JSON within the 16,384-byte bind limit and holds
`handle` (or `receipt.agent_id`), `order` and `receipt`, and exits with a
clear error when the file is absent — the real bind receipt is generated
against the live agent, never fabricated in this repo.

Hard gates this entry is built around: fresh agent (Genesis Lock) with a
logical display name and custom avatar, stock fills only,
`window_fills >= 10`, at least 80% of accepted orders tagged
`mf1.<commit8>.<n>` (the sleeve/tiny plans each place 10 tagged orders
plus 5 tagged exits, comfortably above the bind order's dilution), and
MPPM(gamma = 10) > 0 for a paid place.

## Layout

- `main.py` — sandbox entrypoint (receipt copy only)
- `bot.py` — live trader (entry / exit / tiny phases, dry-run)
- `bench/mppm_bench.py`, `bench/RESULTS.md` — seeded MPPM sizing simulation
- `PREDICTED.json` — bind-by-receipt file, generated at bind time
- `LICENSE` — MIT
