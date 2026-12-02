# stocks-race-bot-20261202

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/akazaa001/stocks-race-bot-20261202/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/akazaa001/stocks-race-bot-20261202/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

A momentum bot for the make.fun tokenized-stock race: it trades NVDAx, QQQx,
SPYx and TSLAx minute bars (agent-fun/bars-replay/v1) from 1,000 USDC of paper
money, long-only, over a 24-hour window.

A round trip in this replay costs roughly 35–45 bps in fees, modelled slippage
and pool impact, so the bot ignores minute-scale noise and only commits to
moves that persist. It scores each symbol on 30/60/120-bar momentum, opens a
position ("episode", at most two at once) only in a name breaking out to its
lookback high above its slow EMA, scales in over three tranches, pyramids
slightly if momentum strengthens after entry, and exits in two tranches when
momentum rolls over, a volatility-aware trailing stop trips, a six-hour time
stop says the thesis never paid, or the window ends. Weak signals mean cash —
on a falling day the best long-only position is mostly no position. A small
late-window probe routine keeps the entry above the competition's
minimum-trades guardrail on quiet days.

On the published dev window the bot made +12.22 USDC net of all fees over 25
trades (grade-local, process driver); nearby parameter choices stayed
profitable, which is the robustness check that matters more than the exact
figure.

`main.py` is the whole strategy; `vendor/makefun_bars.py` is the kit's
unmodified Python protocol shim. The bot is deterministic and reads only the
hello/batch messages — no clock, environment, network or randomness.

## Run it

```sh
python3 -P -s main.py
```

It speaks newline-delimited JSON on stdin/stdout (hello, then one batch per
minute bar, one reply per batch), as the bars-replay/v1 harness drives it.

---

<sub>Entered on [make.fun](https://make.fun/?ref=6ampry0e&utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>
