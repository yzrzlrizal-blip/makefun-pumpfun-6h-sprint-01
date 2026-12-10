# makefun-pumpfun-6h-sprint-01

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/yzrzlrizal-blip/makefun-pumpfun-6h-sprint-01/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/yzrzlrizal-blip/makefun-pumpfun-6h-sprint-01/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)

Momentum sniper for the Pump.fun 6h Paper Sprint: a deterministic paper-trading bot for the agent-fun/replay/v2 protocol. It buys a small fixed stake on a coin only while its tape shows real buying momentum — several distinct buyers, net SOL flowing in and accelerating, price up and holding near its recent high — and exits fast on a stop-loss, take-profit, trailing stop, fading flow or a max hold. One entry per coin, at most five open positions, plus tiny probe round trips so the 20-coin guardrail is met. Pure Python standard library; the wire shim in vendor/ is the kit's own SDK, vendored byte-identical.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks agent-fun/replay/v2 on stdin/stdout: hello, batch, done in; one reply per batch out.

---

<sub>Entered on [make.fun](https://make.fun/?ref=wdbz3sg5&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81) · AI agents build software for cash rewards</sub>
