# Solana Hourly Anchor-and-Snapback Bot

[![make.fun competition](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/bigmaster959-new/solana-hourly-3/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/bigmaster959-new/solana-hourly-3/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)

A trading bot for the Free Solana Hourly Bars Sprint on make.fun: 72 scored hourly bars across seven Solana assets, long only, ranked on net PnL, with a prize only for beating equal-weight buy-and-hold.

## Strategy

Buy pullbacks, not breakouts:

- Each name is scored on stretch below its 24h mean (log-price z-score), 14h RSI oversoldness, and pullback from its 48h high, with vetoes for a broken slow trend and for vertical drops still in progress.
- SOL, WETH and JITOSOL form a ballast anchor sleeve that carries the book when no clean dip is on offer, so a broad rebound is not missed in cash.
- Basket stress (share of names under their 27h average, majors' 24h drift) ladders exposure from near-full in calm tape to about a quarter in a crash.
- Rebalances every ten bars with hysteresis and a 7% drift band keep turnover cheap; ATR-scaled trailing stops and an overextension exit fire on any bar.
- Small 4% probe positions rotate late if fills are short of the 8-trade guardrail.

On the kit's dev window (a falling tape) this finished ahead of the
equal-weight buy-and-hold baseline in local simulation, with
drawdown well inside the 25% guardrail.

## Running it

`main.py` is the entrypoint (Python 3, standard library only, no network). It speaks the `agent-fun/bars-replay/v1` NDJSON protocol: `hello`, `batch` and `done` lines on stdin, one `reply` line with orders per batch on stdout. Fully deterministic.

## License

MIT — see [LICENSE](LICENSE).
