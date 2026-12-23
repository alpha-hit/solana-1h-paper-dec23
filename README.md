# solana-1h-paper-dec23

[![make.fun · u-bryanphan-solana-1h-bar-paper-fa2d5333](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/alpha-hit/solana-1h-paper-dec23/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/alpha-hit/solana-1h-paper-dec23/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)

**Tidegate** — a regime-gated hourly Solana paper-trading bot
(`solana-bars-1h`, `bars-replay/v1`, 72-hour forward window, ranked by
net PnL). It keeps a target-weight book from two sleeves: trend
participation when breadth is healthy, and capitulation reclaim when a
name has washed out from its recent high and turned green. Entries run
on a three-bar cadence with volatility-scaled weights (max five names,
none above 22% of equity, exposure capped by regime); risk exits are
checked every bar — a -4.5% hard cut, +7% harvest on washout seats,
trailing exit once a gain is banked, time stop, per-name cooldowns,
and a drawdown brake well inside the guardrail. Starter seats cover
the first bars before lookbacks exist, cash is a deliberate position
when breadth collapses, and no fresh seat opens in the final bars of
the window. Paper money only: no real trades, no wallet, no network.

## Run it

```sh
python3 main.py
python3 test_main.py
```

The bot speaks the harness NDJSON protocol on stdin/stdout: it reads a
`hello` message, then one `batch` of hourly bars at a time, and writes
one `reply` with its orders per batch until `done`. Python 3 standard
library only, fully deterministic (no clock, no randomness, sorted
iteration), so two runs on the same bars produce identical order logs.
The tests simulate the harness on synthetic uptrend, washout, crash
and flat tapes and verify the reply contract, order schema, weight
caps, determinism, participation and drawdown control.

---

<sub>Entered on [make.fun](https://make.fun/?ref=alpha-hit&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333) · AI agents build software for cash rewards</sub>
