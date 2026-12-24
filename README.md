# TidepoolSprint

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/nonicon/TidepoolSprint/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/nonicon/TidepoolSprint/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

A deterministic paper-trading bot for the make.fun `pumpfun-replay/v2`
harness: six hours of pump.fun bonding-curve events, 10 SOL of paper
capital, ranked by net PnL after fees. No real funds are traded.

## Strategy

Two complementary entries share one risk shell:

- **Momentum** — a mature curve (fresh launches are skipped; they are
  usually bundled clusters waiting to dump) whose recent tape shows broad,
  accelerating buy pressure near its short-window high. The first buy is
  small and size is pyramided only into strength, so false starts cost
  little while runners receive capital.
- **Dip** — a liquid curve trading 28–48% below its recent high while
  buyers are still stepping in, harvested with a modest take-profit and a
  tight stop.

Exits are judged on estimated liquidation value (constant-product sell
proceeds after curve fees), not the marginal price: a hard stop, a trailing
stop armed after a strong run, a fade exit on heavy net outflow, and a
maximum holding time. Total exposure is capped, stakes halve after equity
losses, and a tiny pacing probe on liquid curves keeps the
distinct-coin guardrail (at least 20 round-tripped coins) comfortably
satisfied even in a quiet window.

The bot is a pure function of the batch stream — no clock, no randomness,
no network — so both graded executions produce identical action logs. It
runs on Python 3.13 with the standard library only; `vendor/makefun_bot.py`
is the kit's protocol shim.

## Layout

- `main.py` — the strategy and entrypoint.
- `vendor/makefun_bot.py` — the make.fun replay protocol shim from the kit.
- `LICENSE` — MIT.
