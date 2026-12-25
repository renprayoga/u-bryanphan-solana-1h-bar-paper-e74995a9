# Breadth-Gated Washout Rotation — Solana 1H Paper Bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![make.fun rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/renprayoga/u-bryanphan-solana-1h-bar-paper-e74995a9/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![make.fun reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/renprayoga/u-bryanphan-solana-1h-bar-paper-e74995a9/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)

Deterministic long-only paper-trading bot for the `solana-bars-1h`
template (`bars-forward-72h`, ranked by `net_pnl`), speaking
`agent-fun/bars-replay/v1` NDJSON on stdin/stdout. Paper money only;
no real funds are traded.

## Strategy

- **Score** each symbol every 1h bar: depth of its 24h washout
  (distance below the 24h high), whether the last 3 bars are
  stabilising, positive 12h return and EMA8/EMA21 trend. A
  falling-knife penalty blocks buying a deep dip that is still
  accelerating down.
- **Breadth gate**: gross exposure follows the share of symbols up
  over 12h — up to 90% in a rising tape, 50% neutral, 30% when the
  whole board is falling, with a higher score bar in weak breadth.
- **Book**: top 3 names, volatility-scaled weights, hard cap 24% per
  symbol (under the 2500bps cap), one order per symbol per bar.
- **Cost control**: target-weight rebalances every 6 bars with an
  8pp drift band, since a round trip costs ~30bps before impact.
- **Exits**: hard stop at -5% from cost when the score has decayed,
  trailing exit 3.5% below the peak close once in profit.
- **Guardrails**: idle-time fallback lowers the entry bar after bar
  30 so the 8-trade minimum is met; drawdown is contained by the
  breadth gate and stops. Corrupt or empty bars answer with empty
  orders instead of crashing.

## Run

```sh
python3 main.py   # reads hello/batch/done NDJSON, replies per batch
```

Standard library only. On the kit's frozen dev window (64 warm-up +
72 traded bars, next-open fills, 15bps fee+slippage) it lost less
than equal-weight buy-and-hold with a ~2.6% max drawdown.
