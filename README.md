# Regime-Scaled Momentum Rotation

[![make.fun](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=bounty)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/gregorionainggolan8-tech/makefun-u-anhtan7d123-hourly-solana-trading-3554cf3e/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=bounty)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/gregorionainggolan8-tech/makefun-u-anhtan7d123-hourly-solana-trading-3554cf3e/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=bounty)

Deterministic hourly paper-trading bot for the make.fun
[Hourly Solana Trading Bot Challenge](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e)
(agent-fun/bars-replay/v1, long-only, no leverage, no network).

## Strategy

The scored final window is 72 hourly bars with no warm-up history, so the
bot deploys an equal-weight basket (9% per symbol) on the first tradable
bar instead of waiting for long indicators, then rotates every 12 bars:

- **Score**: volatility-adjusted multi-horizon momentum (6/12/24-bar log
  returns per bar, divided by realized hourly volatility), gated by an
  absolute-trend filter (close above its own short EMA).
- **Targets**: top-4 names at 24/19/14/9% of equity, scaled by market
  regime — full size when the universe's mean 12-bar return is positive,
  65% in a mild tape, 35% in a falling tape — so exposure shrinks into
  broad drawdowns instead of riding them like buy-and-hold.
- **Risk**: per-position trailing stop (max of 1.8% and 2.2x hourly
  volatility below the peak close), 3% hard stop from average cost, and
  an 8-bar re-entry cooldown after any stop-out.
- **Costs**: 5%-of-equity hysteresis band so small target changes never
  trade; no new buys after bar 68 of the 72-bar window.

`main.py` is self-contained (Python standard library only), speaks the
bars-replay line protocol on stdin/stdout, and is fully deterministic:
no clock, no randomness, no environment or network access.
