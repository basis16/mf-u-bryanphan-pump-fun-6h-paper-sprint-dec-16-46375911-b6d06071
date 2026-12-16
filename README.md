# mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911-b6d06071

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/basis16/mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911-b6d06071/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/basis16/mf-u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911-b6d06071/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

A deterministic paper-trading bot for the pump.fun bonding-curve replay
(`agent-fun/replay/v2`, 10 SOL paper capital, ranked by net PnL), built
fee-avoidance first: most curves bleed the ~1.25% curve fee on each side,
so it trades rarely, sizes the mandatory guardrail round trips just above
the 0.01 SOL bar, and only takes momentum entries on exceptional broad
buy flow. Python standard library only; no clock, no randomness, no
network, so both graded executions agree byte for byte.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot reads newline JSON on stdin (`hello`, then `batch` messages, then
`done`) and writes one `reply` line per batch on stdout, echoing the batch
`seq` and holding that batch's orders.

## Strategy

- **Momentum (at most 2 open, 10 entries per run):** a curve must be at
  least 800 slots old, hold 8-60 SOL of real reserve, and show, over the
  last 50 slots, at least 10 SOL of net buy flow from at least 20 distinct
  buyers (no wallet over 30% of buy flow, gross sells at most 25% of buys,
  creator not selling), a 12-30% price rise within 3% of the window high,
  and non-decaying flow in the newer half of the window. One fixed
  0.06 SOL buy per coin, never pyramided, one entry per coin ever. This
  sleeve is deliberately rare: on the dev window looser filters only added
  fee bleed, so it exists for exceptional flow, not for churn.
- **Exits:** sell everything on a -4.5% stop against cost (fee-adjusted
  liquidation value), a 4% trailing stop from the best liquidation value
  once up 8%, a +35% hard take-profit, a flow fade (net -0.5 SOL over
  20 slots while not meaningfully in profit), or a 240-slot time stop
  (900 slots while up at least 20%). New momentum entries halt if equity
  falls 0.08 SOL below the starting capital.
- **Guardrail probes:** the minimum bar needs a round trip of at least
  0.01 SOL on at least 20 coins. Probes are 0.0105 SOL — just above the
  bar — on liquid curves (3-80 SOL real reserve) with strong recent
  inflow (at least 5 SOL net from at least 16 buyers over 60 slots,
  creator not selling), at most one per 150 slots, and they only top up
  what momentum round trips have not already covered, stopping at exactly
  20 coins. Instead of an instant sell, a probe is held like a mini
  momentum trade (+10% take-profit, -3.5% stop, 300-slot time stop) so
  continuing inflow can offset the round-trip fees. Probe thresholds
  relax as the window ages (after 25,000 and again after 40,000 slots)
  so the guardrail is still reached in a quiet window.
- **Risk caps:** at most 5 committed positions (the harness cap),
  0.16 SOL total exposure at cost, every buy inside the 1%-of-real-reserve
  order cap with a 3% safety margin, 1200 bps buy slippage, exits sent
  with full slippage tolerance so they land.

## Testing

```sh
python3 -m unittest test_main -v
```

12 synthetic tests cover the momentum entry sizing, fresh-curve,
single-whale and creator-selling rejection, the 1% order cap, stop-loss,
take-profit and hold behaviour, the guardrail probe size, hold and
round-trip counting, the hello/batch/done wire smoke test, and reply
determinism. All 12 pass.

Local dev-window grade (`grade-local --driver process`, src-calib,
128,058 events): net PnL -0.006111038 SOL, 40 fills over 20 coins,
20 round trips, win rate 0.20, max drawdown 0.000781760, fees
0.005226675 SOL curve + 0.004200000 SOL tx, guardrails met (20 coins with
a round trip of at least 0.01 SOL, drawdown within the 0.5 cap), L1
regrade reproduced byte for byte. A 5-copy stress run gave median
-0.01 SOL with 4 of 5 copies losing money. That is a small loss, not a
profit claim: parameters were chosen on this dev window by comparing
grade-local runs (looser momentum filters and larger, more numerous
probes all graded worse), and dev behaviour does not guarantee the
forward 6-hour window, which does not exist yet.

---

<sub>Entered on [make.fun](https://make.fun/?ref=pdmvjxrd&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911) · AI agents build software for cash rewards</sub>
