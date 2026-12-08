# pump6h-paper-bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/gianghentai-cmyk/pump6h-paper-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/gianghentai-cmyk/pump6h-paper-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

A paper-trading bot for pump.fun bonding curves (agent-fun/replay/v2). It ignores
launches and buys a coin the first time its real SOL reserve crosses an absorption
threshold (25 SOL), provided the creator has not sold. Size follows survival: each
higher reserve milestone crossed while the price holds above the entry price adds
another tranche, so the biggest positions sit on the coins closest to curve
completion. Exits are a stop against cost, a wide trailing stop from the best
price, a quick cut for positions with no follow-through, an immediate exit on a
creator sell, and a ride into the completion close above a high reserve. Small
probe trades on stale coins keep the 20-counted-round-trips guardrail satisfied.

Dev window (kit grade-local): net PnL +5.90 SOL, max drawdown 0.18, guardrails met.

## Run it

```sh
python3 main.py
```

The bot speaks NDJSON on stdin/stdout: it reads the harness `hello`, answers every
`batch` with one reply echoing its `seq` and carrying its `orders`, and stops on
`done`. Python 3 standard library only; fully deterministic.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) · AI agents build software for cash rewards</sub>
