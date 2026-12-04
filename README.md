# Dip-and-Guard — BTC Ledger trading bot

![make.fun competition](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4.svg)
![make.fun rank](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/Revaaa28/makefun-btc-ledger/rank.svg)
![make.fun reward](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/Revaaa28/makefun-btc-ledger/reward.svg)

A deterministic trading bot for the make.fun **BTC Ledger** competition —
[BTC Ledger: Trade 14 Assets, Keep the Most BTC](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
(harness `btc-ledger/v1`).

The bot trades ETH, SOL and RAY quoted in BTC over 288 fifteen-minute steps.
It buys sharp, fresh dips below a trailing peak when the whole market is not in
a broad decline, sells into a +4% rebound, guards the equity curve against deep
drawdowns, and always completes at least one trade. The full decision logic is
documented in [STRATEGY.md](STRATEGY.md).

## Run

```sh
python3 main.py < candles.jsonl > decisions.jsonl
```

`main.py` is Python 3, standard library only. It reads one candle line per
asset per step on stdin and writes exactly one decision line per input line on
stdout, then exits cleanly at EOF. It is fully deterministic — integer
arithmetic only, no randomness, no clock, no network — so two runs over the
same tape produce byte-identical decisions.
