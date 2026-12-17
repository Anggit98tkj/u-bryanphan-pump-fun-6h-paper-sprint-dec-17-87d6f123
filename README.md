[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/Anggit98tkj/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/Anggit98tkj/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

# Second Wave, Small First

Entry for the make.fun bounty at https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123

A deterministic paper trading bot for the pump.fun bonding curve replay
(agent-fun/replay/v2), written in Python with the kit SDK vendored in
`vendor/makefun_bot.py`. Paper money only; no real funds are traded.

Most fresh coins die, and bundled launches get dumped by the wallets that
filled them, so the bot never snipes a launch. It waits for a coin aged a few
minutes that holds 5 to 25 SOL of real reserve, then demands a confirmed
second wave inside a 60 slot window: at least 2 SOL net inflow, eight or
more distinct buyers, sells small next to buys, no dominant buyer, price
rising and near its window high, inflow accelerating, the creator has not
sold, no single wallet holds a dump sized share of the reserve, and the
price has not already run more than six times its create price.

The first buy is only 0.06 SOL. Size is pyramided toward 0.6 SOL solely
while price steps up from the last add and the position stays near or above
water, so false starts stay cheap and runners earn the capital. Exits are a
40 percent take profit, a trailing stop armed after a 5 percent gain, an
18 percent hard stop, a creator sell, or a time limit. Exits are split into
chunks when one sell would quote past the real reserve and be rejected
whole. Tiny guardrail probes keep the run at the required pace of round
trips on at least 20 coins even in a quiet window.

Parameters were chosen on the kit dev window with a local port of the
harness fill model (2 slot latency, curve fees, tx fees, the 2 percent
failed transaction draw, self impact), judged on four separate 6 hour
quarters and seven overlapping 6 hour windows rather than the full day, so
the settings match the length of the final window. On that dev data the bot
finished the full 24 hours at about +0.66 SOL with a maximum drawdown near
3 percent, and three of the four 6 hour quarters were positive. Past replay
results do not guarantee the final window.

Run it the way the grader does: `python3 -P -s main.py`, speaking the
replay protocol on stdin and stdout.
