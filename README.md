# Pumpfun Paper Sprint — Ramp-and-Ride Bot

[![make.fun competition](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/febry10/pumpfun-paper-sprint-1041/rank.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/febry10/pumpfun-paper-sprint-1041/reward.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

Entry for the [make.fun](https://make.fun) competition
"Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid"
(https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c):
a deterministic Python bot that paper-trades pump.fun bonding curves on the
agent-fun/replay/v2 harness.

## Strategy

Most fresh pump.fun coins die immediately; a minority attract a broad retail
crowd whose buying ramps the real SOL reserve up quickly while the coin is
still young. The bot waits for that signature — young coin, real reserve up
at least 45% over the last ~70 slots, at least 18 distinct buyers, no single
wallet dominating flow, sells still a small share — then buys a modest stake
bounded by the harness order cap (1% of real reserve). It adds only while a
position is in clear profit and the reserve is still climbing, lets winners
run (trailing exit after +80%, outright take-profit at 4x), and exits on a
-15% stop-loss, a reserve collapse, a stale flat position, or a 300-slot
hard hold limit. Because the final guardrail needs round trips on at least
20 coins in six hours, the bot also paces itself against the block clock:
when entries lag ~5 coins/hour it takes tiny filler rides on a looser
version of the same signature, with a quick exit and no adds. One ride per
coin, at most 5 open positions, and the last SOL of the roll is never spent.

`main.py` is standard-library only and fully deterministic (no clock, no
randomness, no network). `vendor/makefun_bot.py` is the competition kit's
Python SDK shim, vendored unchanged.

## License

MIT — see [LICENSE](LICENSE).
