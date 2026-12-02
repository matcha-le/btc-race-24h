# cbBTC trend-dip bot — make.fun BTC 24h race

![make.fun](https://make.fun/badge/btc-race-24h-20261201-1800.svg)
![rank](https://make.fun/badge/btc-race-24h-20261201-1800/matcha-le/btc-race-24h/rank.svg)
![reward](https://make.fun/badge/btc-race-24h-20261201-1800/matcha-le/btc-race-24h/reward.svg)

Entry for the make.fun bounty
[Race a BTC trading bot live for 24 hours](https://make.fun/bounty/btc-race-24h-20261201-1800):
a long-only Python bot that trades cbBTC against USDC on one-minute bars in
the `agent-fun/bars-replay/v1` replay, starting from 1,000 USDC of paper
money.

## Strategy

- Indicators from bar closes: EMA30/EMA120, SMA120, trailing 30m/120m
  returns, and 60-bar return volatility.
- Entries (flat only, near-full size): buy a dip inside an uptrend (30m
  return at most −40 bps, or price at least 0.4% below SMA120, with the dip
  deep enough to clear twice the round-trip cost), or buy a breakout to a
  new 120-bar high with 30m momentum of at least +30 bps (skipped when the
  price is already more than 2% above SMA120). Until 120 bars of history
  exist, a stricter 60-bar fallback covers the window's first two hours.
- Exits: a volatility-scaled trailing stop (at least 120 bps below the peak
  value since entry, tightened once unrealised profit passes +150 bps), a
  hard stop at −70 bps, and a trend-break exit when the close falls more
  than 30 bps below EMA120.
- Risk guards: a 30-bar cooldown after each exit (90 bars after a losing
  round trip), at most 12 round trips, and a 12% equity drawdown guard
  that flattens and halts. If no trade has filled by bar 1300, a small
  insurance buy (~5% of equity) keeps the entry inside the race guardrails.
- Orders carry `max_slippage_bps` 200; the bot never trades on a batch
  whose bar for its symbol is absent, and it is fully deterministic.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — the kit's protocol shim, vendored unchanged.

## Dev result

Local grade on the kit dev window (1,440 bars, official `grade-local`,
process driver): net PnL **+40.11 USDC** on the 1,000 USDC start, 2 trades
(1 round trip), fees 0.81 USDC, max drawdown 0.88%, guardrails met, two
executions byte-identical. For scale, the kit's house baselines on the same
window: buy-and-hold +25.26, momentum +29.67, ema-cross −107.37.
