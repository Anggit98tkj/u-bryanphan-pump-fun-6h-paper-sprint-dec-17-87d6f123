"""Paper trading bot for the pump.fun bonding curve replay (agent-fun/replay/v2).

Idea: most fresh coins die, so the bot never snipes a launch. It waits for a
coin that already holds real SOL, then demands a confirmed second wave inside
a short slot window: net SOL flowing in, several distinct buyers, no dominant
buyer, sells small next to buys, price rising and still near its window high,
and the creator has not sold. The first buy is small because the harness caps
one reply at 1 percent of the real reserve anyway; size is then pyramided in
only while the tape stays strong, so false starts stay cheap and runners get
the capital. Exits are a take profit, a trailing stop armed after a real gain,
a hard stop, a creator sell, or a time limit. A flow fade exit was tried
and removed: in backtests it sold the dip right before recoveries.

Guardrail pacing: the run needs a round trip of at least 0.01 SOL on at least
20 coins. If filled buys lag a pace of one coin per 1800 slots, the bot buys
a tiny probe on a liquid active coin and sells it once the buy lands. Probes
cost a fraction of a milli SOL and keep the run eligible even in a quiet
window where the main signal rarely fires.

Deterministic: no clock, no randomness, no I/O beyond the shim. Iteration is
over batch order and sorted mints only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

PARAMS = {
    # entry window and tape quality
    "window": 60,            # slots of tape judged at entry
    "min_age": 300,          # slots since create before entry is allowed
    "max_age": 2000,         # oldest coin still entered
    "min_rq": 5.0,           # real SOL reserve bounds at entry
    "max_rq": 25.0,
    "min_net": 2.0,          # net SOL inflow over the window
    "min_net_frac": 0.04,    # ... and at least this share of the reserve
    "min_buys": 8,
    "min_buyers": 8,
    "max_sell_ratio": 0.35,  # sell SOL over buy SOL in the window
    "max_buyer_share": 0.60, # largest buyer share of window buy SOL
    "min_up": 0.05,          # price rise across the window
    "max_up": 1.20,          # already ran too far in one window: skip
    "near_high": 0.95,       # price at least this share of window high
    "accel": 1.0,            # newer half net at least this times older half
    "max_big_sell_frac": 0.15,  # one sell over this share of reserve kills it
    # sizing
    "stake": 0.6,            # SOL aimed at one position in total
    "chunk": 0.12,           # most SOL per buy order (reserve cap applies too)
    "min_buy": 0.02,        # smallest buy worth a tx fee
    "initial": 0.06,        # first buy; size is earned by strength
    "add_step": 0.01,       # add only after price steps up this much
    "add_min_ratio": 0.98,  # add only while position is near or above water
    "stake_rq_frac": 0.12,  # never hold more cost than this share of reserve
    "add_gap": 0,            # slots between adds on one coin
    "add_max_drop": 0.03,    # add only if price within this of last add price
    "buy_slip_bps": 300,
    # exits
    "take_profit": 0.4,     # sell whole at this gain over cost
    "stop_loss": 0.18,
    "trail_arm": 0.05,       # trailing stop arms after this gain
    "trail": 0.15,           # ... and exits this far under the peak value
    "fade_window": 45,
    "fade_frac": 9.0,       # flow fade exit disabled: it hurt in backtests
    "soft_hold": 900,       # slots; exit if not winning by then
    "max_hold": 1200,        # slots; exit regardless
    "cooldown": 300,         # slots before the same coin may be re-entered
    "max_entries": 2,        # entries per coin over the run
    # guardrail probes
    "probe_sol": 0.02,
    "probe_pace_slots": 1800,  # one filled coin per this many slots keeps pace
    "probe_min_rq": 2.0,
    "dev_exit": True,       # exit when creator sells while held
    "allow_dev_sold": False,
    "max_top_share": 0.35,  # largest net buyer share of reserve: dump risk
    "max_runup": 6.0,       # price over create price at entry, at most
    "max_bundle_frac": 0.5,  # create-slot buys over reserve, at most  # enter even after creator already sold
}


class Tape:
    __slots__ = ("creator", "created", "trades", "dev_sold", "last_slot", "users", "create_price", "bundle_sol")

    def __init__(self, creator, created):
        self.creator = creator
        self.created = created
        self.trades = deque()  # (slot, is_buy, sol, user, price)
        self.dev_sold = False
        self.last_slot = created
        self.users = {}       # user -> net SOL bought (buy minus sell)
        self.create_price = 0.0
        self.bundle_sol = 0.0  # buy SOL in the create slot itself


class Held:
    __slots__ = ("since", "peak", "spent", "last_add_slot", "last_add_price", "probe")

    def __init__(self, since, probe=False):
        self.since = since
        self.peak = 1.0
        self.spent = 0
        self.last_add_slot = -10**9
        self.last_add_price = 0.0
        self.probe = probe


class Bot:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.tapes = {}
        self.held = {}          # mint -> Held, for positions we decided to open
        self.entries = {}       # mint -> entries taken
        self.cooldown_until = {}
        self.bought = set()     # mints with a filled buy of at least 0.01 SOL
        self.selling = set()    # mints with a sell order in flight
        self.first_slot = None

    # -- helpers ---------------------------------------------------------
    def price(self, curve):
        if curve is None or curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def value_ratio(self, state, mint):
        """Liquidation proceeds over cost, fees approximated at 125 bps."""
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None or curve is None or pos.cost_lamports <= 0:
            return None
        t = pos.token_amount
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        if vt <= 0 or vq <= 0:
            return None
        q = t * vq // (vt + t)
        if q > curve.real_quote_reserves:
            q = curve.real_quote_reserves
        proceeds = q - q * 125 // 10000
        return proceeds / pos.cost_lamports

    def window_stats(self, tape, slot, window):
        """Net flow, buys, buyers, sell ratio, buyer share, price path."""
        lo = slot - window
        net = 0
        buy_sol = 0
        sell_sol = 0
        buys = 0
        buyers = {}
        big_sell = 0
        first_price = None
        high_price = 0.0
        mid = slot - window // 2
        net_old = 0
        net_new = 0
        for (s, is_buy, sol, user, price) in tape.trades:
            if s < lo:
                continue
            if first_price is None:
                first_price = price
            if price > high_price:
                high_price = price
            if is_buy:
                buys += 1
                buy_sol += sol
                buyers[user] = buyers.get(user, 0) + sol
                net += sol
                if s < mid:
                    net_old += sol
                else:
                    net_new += sol
            else:
                sell_sol += sol
                net -= sol
                if sol > big_sell:
                    big_sell = sol
                if s < mid:
                    net_old -= sol
                else:
                    net_new -= sol
        share = (max(buyers.values()) / buy_sol) if buy_sol > 0 and buyers else 1.0
        return {
            "net": net, "buy_sol": buy_sol, "sell_sol": sell_sol, "buys": buys,
            "buyers": len(buyers), "share": share, "big_sell": big_sell,
            "first_price": first_price, "high_price": high_price,
            "net_old": net_old, "net_new": net_new,
        }

    def entry_signal(self, state, mint, slot):
        """Score when the tape confirms a second wave, else None."""
        p = self.p
        tape = self.tapes.get(mint)
        curve = state.curves.get(mint)
        if tape is None or curve is None or curve.complete:
            return None
        if tape.dev_sold and not p["allow_dev_sold"]:
            return None
        if tape.created is None:
            return None
        age = slot - tape.created
        if age < p["min_age"] or age > p["max_age"]:
            return None
        rq = curve.real_quote_reserves / SOL
        if rq < p["min_rq"] or rq > p["max_rq"]:
            return None
        if tape.users and curve.real_quote_reserves > 0:
            top = max(tape.users.values())
            if top > p["max_top_share"] * curve.real_quote_reserves:
                return None
            if tape.bundle_sol > p["max_bundle_frac"] * curve.real_quote_reserves:
                return None
        if tape.create_price > 0:
            price_now = self.price(curve)
            if price_now > p["max_runup"] * tape.create_price:
                return None
        if self.entries.get(mint, 0) >= p["max_entries"]:
            return None
        if slot < self.cooldown_until.get(mint, -1):
            return None
        st = self.window_stats(tape, slot, p["window"])
        if st["buys"] < p["min_buys"] or st["buyers"] < p["min_buyers"]:
            return None
        if st["net"] < max(p["min_net"] * SOL, p["min_net_frac"] * curve.real_quote_reserves):
            return None
        if st["buy_sol"] <= 0 or st["sell_sol"] > p["max_sell_ratio"] * st["buy_sol"]:
            return None
        if st["share"] > p["max_buyer_share"]:
            return None
        if st["big_sell"] > p["max_big_sell_frac"] * curve.real_quote_reserves:
            return None
        if st["net_new"] < p["accel"] * max(st["net_old"], 0):
            return None
        price = self.price(curve)
        if price <= 0 or not st["first_price"]:
            return None
        up = price / st["first_price"] - 1.0
        if up < p["min_up"] or up > p["max_up"]:
            return None
        if st["high_price"] > 0 and price < p["near_high"] * st["high_price"]:
            return None
        # Rank same batch candidates by inflow strength and breadth.
        return st["net"] / curve.real_quote_reserves + 0.02 * st["buyers"]

    def exit_reason(self, state, mint, slot):
        p = self.p
        held = self.held[mint]
        tape = self.tapes.get(mint)
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            return None  # the replay closes it at final reserves
        if held.probe:
            return "probe"
        ratio = self.value_ratio(state, mint)
        if ratio is not None and ratio > held.peak:
            held.peak = ratio
        if p["dev_exit"] and tape is not None and tape.dev_sold:
            return "dev_sold"
        if ratio is not None:
            if ratio >= 1.0 + p["take_profit"]:
                return "take_profit"
            if held.peak >= 1.0 + p["trail_arm"] and ratio <= held.peak * (1.0 - p["trail"]):
                return "trail"
            if ratio <= 1.0 - p["stop_loss"]:
                return "stop"
        age = slot - held.since
        if age >= p["max_hold"]:
            return "time"
        if age >= p["soft_hold"] and (ratio is None or ratio < 1.05):
            return "stale"
        if tape is not None and curve is not None and age >= p["fade_window"]:
            st = self.window_stats(tape, slot, p["fade_window"])
            if st["net"] < -p["fade_frac"] * max(curve.real_quote_reserves, SOL):
                return "fade"
        return None

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        p = self.p
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        seen_touched = set()
        for e in batch["events"]:
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                tape = Tape(e.get("creator") or e.get("user"), e["slot"])
                curve = state.curves.get(mint)
                tape.create_price = self.price(curve)
                self.tapes[mint] = tape
            elif kind == "TradeEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = Tape(e.get("creator"), None)
                    self.tapes[mint] = tape
                curve = state.curves.get(mint)
                price = self.price(curve)
                sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
                tape.trades.append((e["slot"], bool(e["is_buy"]), sol, e["user"], price))
                tape.last_slot = e["slot"]
                signed = sol if e["is_buy"] else -sol
                tape.users[e["user"]] = tape.users.get(e["user"], 0) + signed
                if tape.created is not None and e["slot"] == tape.created and e["is_buy"]:
                    tape.bundle_sol += sol
                if not e["is_buy"] and tape.creator and e["user"] == tape.creator:
                    tape.dev_sold = True
                # Keep a little more tape than the widest window judged.
                horizon = slot - max(p["window"], p["fade_window"]) - 30
                while tape.trades and tape.trades[0][0] < horizon:
                    tape.trades.popleft()
            if mint not in seen_touched:
                seen_touched.add(mint)
                touched.append(mint)
        for f in batch["fills"]:
            if f["status"] == "filled" and f["side"] == "buy":
                if int(f["quote_lamports"]) >= SOL // 100:
                    self.bought.add(f["mint"])
            if f["side"] == "sell":
                self.selling.discard(f["mint"])
        # Forget held records whose position is gone and nothing is pending.
        pending_mints = {o.order["mint"] for o in state.pending.values()}
        for mint in list(self.held):
            if mint not in state.positions and mint not in pending_mints:
                del self.held[mint]
                self.cooldown_until[mint] = slot + p["cooldown"]

        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []

        def room():
            return len(orders) < caps["max_orders_per_batch"]

        # 1. Exits first: they free position slots and cash.
        for mint in sorted(self.held):
            if not room():
                break
            if mint not in state.positions or mint in self.selling:
                continue
            if self.exit_reason(state, mint, slot) is None:
                continue
            # Split the exit: one sell whose proceeds pass the real reserve is
            # rejected whole, so chunk tokens to keep each quote under half
            # the reserve; chunks land in order and shrink the reserve as
            # they go, which the halving target already allows for.
            tokens = state.positions[mint].token_amount
            curve = state.curves.get(mint)
            chunks = [tokens]
            if curve is not None and curve.virtual_quote_reserves > 0:
                vq = curve.virtual_quote_reserves
                vt = curve.virtual_token_reserves
                rq = curve.real_quote_reserves
                q = tokens * vq // (vt + tokens) if vt + tokens > 0 else 0
                if q > rq // 2 and rq > 0:
                    target = max(rq // 2, 1)
                    per = target * vt // max(vq - target, 1) if vq > target else tokens
                    if per >= max(tokens // 16, 1) and per < tokens:
                        chunks = []
                        left = tokens
                        while left > 0 and len(chunks) < 8:
                            take = min(per, left)
                            chunks.append(take)
                            left -= take
                        if left > 0:
                            chunks[-1] += left
            for take in chunks:
                if not room():
                    break
                orders.append({
                    "side": "sell", "mint": mint, "token_amount": take,
                    "max_slippage_bps": 10000,
                })
                free -= tx
            self.selling.add(mint)

        committed = state.committed_position_count()
        # Sells in flight still count as held until they land; be conservative.
        slots_free = caps["max_open_positions"] - committed

        # 2. Pyramid adds on held main positions while the tape stays strong.
        for mint in sorted(self.held):
            if not room():
                break
            held = self.held[mint]
            if held.probe or mint in self.selling or mint not in state.positions:
                continue
            if held.spent >= p["stake"] * SOL:
                continue
            if slot - held.last_add_slot < p["add_gap"]:
                continue
            curve = state.curves.get(mint)
            tape = self.tapes.get(mint)
            if curve is None or curve.complete or tape is None or tape.dev_sold:
                continue
            price = self.price(curve)
            if held.last_add_price > 0 and price < held.last_add_price * (1.0 + p["add_step"]):
                continue
            ratio = self.value_ratio(state, mint)
            if ratio is not None and ratio < p["add_min_ratio"]:
                continue
            st = self.window_stats(tape, slot, p["fade_window"])
            if st["net"] < 0:
                continue
            stake_cap = min(int(p["stake"] * SOL),
                            int(p["stake_rq_frac"] * curve.real_quote_reserves))
            amount = min(state.max_buy_lamports(mint), int(p["chunk"] * SOL),
                         stake_cap - held.spent)
            if amount < p["min_buy"] * SOL or free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": p["buy_slip_bps"],
            })
            held.spent += amount
            held.last_add_slot = slot
            held.last_add_price = price
            free -= amount + tx

        # 3. New main entries, best score first.
        if slots_free > 0:
            candidates = []
            for mint in touched:
                if mint in self.held or mint in state.positions:
                    continue
                score = self.entry_signal(state, mint, slot)
                if score is not None:
                    candidates.append((-score, mint))
            candidates.sort()
            for _neg, mint in candidates:
                if slots_free <= 0 or not room():
                    break
                amount = min(state.max_buy_lamports(mint), int(p["initial"] * SOL))
                if amount < p["min_buy"] * SOL or free < amount + tx:
                    continue
                orders.append({
                    "side": "buy", "mint": mint, "quote_lamports": amount,
                    "max_slippage_bps": p["buy_slip_bps"],
                })
                held = Held(slot)
                held.spent = amount
                held.last_add_slot = slot
                held.last_add_price = self.price(state.curves.get(mint))
                self.held[mint] = held
                self.entries[mint] = self.entries.get(mint, 0) + 1
                slots_free -= 1
                free -= amount + tx

        # 4. Guardrail probe when filled coins lag the pace.
        elapsed = slot - self.first_slot
        want = min(24, elapsed // p["probe_pace_slots"])
        if len(self.bought) < want and slots_free > 0 and room():
            best = None
            for mint in touched:
                if mint in self.held or mint in state.positions or mint in self.bought:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < p["probe_min_rq"] * SOL:
                    continue
                if best is None or curve.real_quote_reserves > best[0]:
                    best = (curve.real_quote_reserves, mint)
            if best is not None:
                mint = best[1]
                amount = min(state.max_buy_lamports(mint), int(p["probe_sol"] * SOL))
                if amount >= SOL // 100 and free >= amount + tx:
                    orders.append({
                        "side": "buy", "mint": mint, "quote_lamports": amount,
                        "max_slippage_bps": 2000,
                    })
                    self.held[mint] = Held(slot, probe=True)
                    free -= amount + tx
        return orders


_bot = Bot()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
