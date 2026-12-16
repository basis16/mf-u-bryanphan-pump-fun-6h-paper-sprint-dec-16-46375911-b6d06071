#!/usr/bin/env python3
"""Deterministic paper-trading bot for the agent-fun/replay/v2 replay.

Design notes (stdlib only; no clock, randomness or network, so the two
graded executions produce byte-identical replies):

* Most bonding curves bleed the ~1.25% curve fee on each side, so the bot
  is built around fee avoidance first and upside second.
* Momentum sleeve: at most two concurrent positions, one fixed 0.06 SOL
  buy, and only on a mature curve showing broad, accelerating buy flow
  (many distinct buyers, no dominant wallet, little sell flow, creator
  not selling, price up moderately and still near the window high).
  Exits: -4.5% stop on fee-adjusted liquidation value, 4% trailing stop
  once up 8%, +35% hard take-profit, flow-fade exit, and a time stop.
  A portfolio equity halt stops new momentum entries after a bad run.
* Guardrail probes: the minimum bar needs a >= 0.01 SOL round trip on at
  least 20 coins. Probes are therefore sized just above the bar
  (0.0105 SOL), picked on liquid curves with strong recent inflow, held
  like mini momentum trades (take-profit / stop / time stop) instead of
  sold instantly, and stopped at exactly 20 covered coins, counting any
  momentum round trips. Probe thresholds relax as the window ages so the
  bar is still reached in a quiet window.

Wire protocol: newline JSON on stdin (hello, then batch messages, then
done); one reply line per batch on stdout echoing the batch seq. u64
amounts travel as decimal strings.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
CURVE_FEE_KEEP = 0.9875  # 1 - (95 + 30) bps, for liquidation estimates

# --- momentum sleeve ---
MOM_MIN_AGE = 800            # slots since CreateEvent
MOM_WINDOW = 50              # entry tape window, slots
MOM_MIN_NET_SOL = 10.0       # net buy flow inside the window
MOM_MIN_BUYS = 22
MOM_MIN_BUYERS = 20
MOM_MAX_BUYER_SHARE = 0.30   # no single wallet dominates buy flow
MOM_MAX_SELL_RATIO = 0.25    # gross sells vs gross buys in window
MOM_MIN_RISE = 0.12          # price rise over the window
MOM_MAX_RISE = 0.30          # beyond this the move is already spent
MOM_NEAR_HIGH = 0.97         # price must sit near the window high
MOM_MIN_REAL_SOL = 8.0       # real reserve band at entry
MOM_MAX_REAL_SOL = 60.0
MOM_STAKE_LAMPORTS = 60_000_000
MOM_MAX_OPEN = 2
MOM_MAX_ENTRIES = 10         # churn cap for the whole run
MOM_STOP = 0.045
MOM_TRAIL_ARM = 0.08
MOM_TRAIL = 0.04
MOM_TAKE_PROFIT = 0.35
MOM_MAX_HOLD = 240           # slots
MOM_HOLD_EXTEND = 900        # time stop while up at least 20%
MOM_FADE_NET_SOL = -0.5      # net flow over 20 slots that forces an exit
EQUITY_HALT_SOL = 0.08       # stop new momentum entries below start - this

# --- guardrail probes ---
PROBE_LAMPORTS = 10_500_000  # just above the 0.01 SOL round-trip bar
PROBE_TARGET_COINS = 20      # exactly the bar; a failed probe re-probes
PROBE_MAX_ATTEMPTS = 30
PROBE_GAP_SLOTS = 150
PROBE_MIN_AGE = 400
PROBE_MIN_REAL_SOL = 3.0
PROBE_MAX_REAL_SOL = 80.0
PROBE_WINDOW = 60
PROBE_MIN_NET_SOL = 5.0
PROBE_MIN_BUYERS = 16
PROBE_MAX_SELL_RATIO = 0.40
PROBE_TAKE_PROFIT = 0.10     # liquidation vs cost
PROBE_STOP = 0.035
PROBE_MAX_HOLD = 300         # slots

MAX_EXPOSURE_LAMPORTS = 160_000_000
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 10_000  # exits must land
TAPE_KEEP_SLOTS = 4000


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Curve:
    __slots__ = ("mint", "created_slot", "creator", "vq", "vt", "real_q",
                 "complete", "tape", "last_trade_slot")

    def __init__(self, mint, created_slot=None, creator=None):
        self.mint = mint
        self.created_slot = created_slot
        self.creator = creator
        self.vq = 0
        self.vt = 0
        self.real_q = 0
        self.complete = False
        # tape rows: (slot, is_buy, lamports, user, price_after_trade)
        self.tape = deque()
        self.last_trade_slot = -1

    @property
    def price(self):
        return self.vq / self.vt if self.vt > 0 else 0.0


class Intent:
    """Why we hold (or are trying to hold) a mint, and since when."""

    __slots__ = ("kind", "entry_slot", "committed", "peak_value", "exiting")

    def __init__(self, kind, slot):
        self.kind = kind            # "mom" or "probe"
        self.entry_slot = slot
        self.committed = 0          # buy lamports sent, filled or not
        self.peak_value = 0.0       # best liquidation value seen, SOL
        self.exiting = False


class Bot:
    def __init__(self, hello):
        caps = hello.get("caps", {})
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.max_order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        fees = hello.get("fees", {})
        self.tx_fee = (_as_int(fees.get("base_fee_lamports"))
                       + _as_int(fees.get("priority_fee_lamports")))
        self.start_cash = _as_int(hello.get("capital", {}).get("lamports"))
        self.cash = self.start_cash
        self.curves = {}
        self.holdings = {}          # mint -> (token_amount, cost_lamports)
        self.intents = {}           # mint -> Intent
        self.pending = {}           # client_id -> order dict
        self.pending_mints = {}     # mint -> pending order count
        self.buy_filled = {}        # mint -> filled buy lamports
        self.round_tripped = set()  # mints with a >= 0.01 SOL round trip
        self.entered = set()        # mints ever entered (one shot each)
        self.mom_entries = 0
        self.probe_attempts = 0
        self.last_probe_slot = -10 ** 9
        self.slot = -1
        self.start_slot = None
        self._next_id = 1
        self._batches = 0

    # ---------------- state folding ----------------
    def _curve(self, mint, created_slot=None, creator=None):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(mint, created_slot, creator)
            self.curves[mint] = curve
        else:
            if curve.created_slot is None and created_slot is not None:
                curve.created_slot = created_slot
            if curve.creator is None and creator is not None:
                curve.creator = creator
        return curve

    def apply_batch(self, batch):
        self.slot = int(batch["slot"])
        if self.start_slot is None:
            self.start_slot = self.slot
        self._batches += 1
        for fill in batch.get("fills", []):
            self.pending.pop(fill.get("client_id"), None)
            mint = fill.get("mint")
            if mint in self.pending_mints:
                self.pending_mints[mint] -= 1
                if self.pending_mints[mint] <= 0:
                    del self.pending_mints[mint]
            if fill.get("status") == "filled":
                if fill.get("side") == "buy":
                    self.buy_filled[mint] = (self.buy_filled.get(mint, 0)
                                             + _as_int(fill.get("quote_lamports")))
                elif fill.get("side") == "sell":
                    if self.buy_filled.get(mint, 0) >= 10_000_000:
                        self.round_tripped.add(mint)
            elif fill.get("side") == "sell":
                intent = self.intents.get(mint)
                if intent is not None:
                    intent.exiting = False  # refused exit: retry next batch
            elif fill.get("side") == "buy":
                # entry refused before any fill: forget the intent so the
                # slot is not stranded (the mint stays in `entered`)
                if self.buy_filled.get(mint, 0) == 0 and mint not in self.holdings:
                    self.intents.pop(mint, None)
        account = batch.get("account", {})
        self.cash = _as_int(account.get("cash_lamports"), self.cash)
        self.holdings = {}
        for pos in account.get("positions", []):
            tokens = _as_int(pos.get("token_amount"))
            if tokens > 0:
                self.holdings[pos["mint"]] = (tokens, _as_int(pos.get("cost_lamports")))
        for mint in list(self.intents):
            if mint not in self.holdings and mint not in self.pending_mints:
                if self.intents[mint].exiting or self.buy_filled.get(mint, 0) > 0:
                    del self.intents[mint]
        for mark in batch.get("marks", []):
            curve = self._curve(mark["mint"])
            curve.vq = _as_int(mark.get("virtual_quote_reserves"))
            curve.vt = _as_int(mark.get("virtual_token_reserves"))
            curve.real_q = _as_int(mark.get("real_quote_reserves"))
        traded = []
        for event in batch.get("events", []):
            kind = event.get("event")
            mint = event.get("mint")
            if not mint:
                continue
            if kind == "CreateEvent":
                curve = self._curve(mint, _as_int(event.get("slot"), self.slot),
                                    event.get("creator"))
                curve.vq = _as_int(event.get("virtual_quote_reserves"))
                curve.vt = _as_int(event.get("virtual_token_reserves"))
                curve.real_q = 0
            elif kind == "TradeEvent":
                curve = self._curve(mint)
                curve.vq = _as_int(event.get("virtual_quote_reserves"))
                curve.vt = _as_int(event.get("virtual_token_reserves"))
                curve.real_q = _as_int(event.get("real_quote_reserves"))
                curve.last_trade_slot = _as_int(event.get("slot"), self.slot)
                amount = _as_int(event.get("sol_amount")) or _as_int(event.get("quote_amount"))
                curve.tape.append((curve.last_trade_slot, bool(event.get("is_buy")),
                                   amount, event.get("user"), curve.price))
                cutoff = self.slot - TAPE_KEEP_SLOTS
                while curve.tape and curve.tape[0][0] < cutoff:
                    curve.tape.popleft()
                traded.append(mint)
            elif kind == "CompleteEvent":
                self._curve(mint).complete = True
        if self._batches % 1000 == 0:
            self._prune()
        return traded

    def _prune(self):
        for mint in list(self.curves):
            if mint in self.holdings or mint in self.intents:
                continue
            if self.curves[mint].last_trade_slot < self.slot - 12000:
                del self.curves[mint]

    # ---------------- measurements ----------------
    def buy_cap(self, curve):
        """Largest buy the harness allows: bps of real reserve, 3% margin."""
        if curve is None or curve.complete:
            return 0
        return curve.real_q * self.max_order_bps // 10_000 * 97 // 100

    def liquidation_sol(self, mint):
        """Fee-adjusted SOL a full sell would return at current reserves."""
        holding = self.holdings.get(mint)
        curve = self.curves.get(mint)
        if not holding or curve is None or curve.vt <= 0:
            return 0.0
        tokens = holding[0]
        gross = curve.vq * tokens / (curve.vt + tokens)
        if curve.real_q > 0:
            gross = min(gross, float(curve.real_q))
        return gross * CURVE_FEE_KEEP / LAMPORTS

    def committed_count(self):
        mints = set(self.holdings)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= order["_lamports"]
        return free

    def exposure_lamports(self):
        total = sum(cost for _, cost in self.holdings.values())
        total += sum(o["_lamports"] for o in self.pending.values()
                     if o["side"] == "buy")
        return total

    def equity_sol(self):
        value = self.cash / LAMPORTS
        for mint in self.holdings:
            value += self.liquidation_sol(mint)
        return value

    def window_stats(self, curve, window):
        """Flow summary over the last `window` slots of the tape."""
        since = self.slot - window
        net = buy_total = sell_total = 0
        buys = 0
        per_buyer = {}
        first_price = 0.0
        high = 0.0
        creator_sold = False
        for slot, is_buy, amount, user, price in curve.tape:
            if slot < since:
                continue
            if first_price == 0.0 and price > 0:
                first_price = price
            if price > high:
                high = price
            if is_buy:
                net += amount
                buy_total += amount
                buys += 1
                per_buyer[user] = per_buyer.get(user, 0) + amount
            else:
                net -= amount
                sell_total += amount
                if curve.creator is not None and user == curve.creator:
                    creator_sold = True
        share = (max(per_buyer.values()) / buy_total
                 if buy_total > 0 and per_buyer else 1.0)
        return {
            "net_sol": net / LAMPORTS,
            "buys": buys,
            "buyers": len(per_buyer),
            "max_buyer_share": share,
            "sell_ratio": (sell_total / buy_total) if buy_total > 0 else 1.0,
            "first_price": first_price,
            "high_price": high,
            "creator_sold": creator_sold,
        }

    def net_flow_sol(self, curve, window):
        since = self.slot - window
        net = 0
        for slot, is_buy, amount, _user, _price in curve.tape:
            if slot >= since:
                net += amount if is_buy else -amount
        return net / LAMPORTS

    # ---------------- signals ----------------
    def momentum_score(self, curve):
        """Positive score only when every momentum filter passes."""
        if curve.complete or curve.created_slot is None:
            return 0.0
        if self.slot - curve.created_slot < MOM_MIN_AGE:
            return 0.0
        real_sol = curve.real_q / LAMPORTS
        if not (MOM_MIN_REAL_SOL <= real_sol <= MOM_MAX_REAL_SOL):
            return 0.0
        stats = self.window_stats(curve, MOM_WINDOW)
        if stats["net_sol"] < MOM_MIN_NET_SOL:
            return 0.0
        if stats["buys"] < MOM_MIN_BUYS or stats["buyers"] < MOM_MIN_BUYERS:
            return 0.0
        if stats["max_buyer_share"] > MOM_MAX_BUYER_SHARE:
            return 0.0
        if stats["sell_ratio"] > MOM_MAX_SELL_RATIO or stats["creator_sold"]:
            return 0.0
        first, high, price = stats["first_price"], stats["high_price"], curve.price
        if first <= 0 or high <= 0 or price <= 0:
            return 0.0
        rise = price / first - 1.0
        if not (MOM_MIN_RISE <= rise <= MOM_MAX_RISE):
            return 0.0
        if price < MOM_NEAR_HIGH * high:
            return 0.0
        # flow must not be decaying: newer half carries the older half
        newer = self.net_flow_sol(curve, MOM_WINDOW // 2)
        older = stats["net_sol"] - newer
        if newer <= 0 or (older > 0 and newer < older):
            return 0.0
        return stats["net_sol"] * (1.0 + 0.1 * stats["buyers"]) * (1.0 + rise)

    def probe_score(self, curve):
        """Positive score for a liquid curve with healthy recent inflow.

        Thresholds relax as the window ages so the 20-coin guardrail is
        still reached in a quiet 6-hour window: strict early (only strong
        inflow), loose late (any liquid, mildly bid curve).
        """
        if curve.complete or curve.created_slot is None:
            return 0.0
        elapsed = self.slot - (self.start_slot or self.slot)
        if elapsed > 40000:
            min_age, min_real, min_net, min_buyers = 200, 1.5, 0.5, 6
        elif elapsed > 25000:
            min_age, min_real, min_net, min_buyers = 300, 2.0, 2.0, 10
        else:
            min_age = PROBE_MIN_AGE
            min_real = PROBE_MIN_REAL_SOL
            min_net = PROBE_MIN_NET_SOL
            min_buyers = PROBE_MIN_BUYERS
        if self.slot - curve.created_slot < min_age:
            return 0.0
        real_sol = curve.real_q / LAMPORTS
        if not (min_real <= real_sol <= PROBE_MAX_REAL_SOL):
            return 0.0
        if self.buy_cap(curve) < PROBE_LAMPORTS:
            return 0.0
        stats = self.window_stats(curve, PROBE_WINDOW)
        if stats["net_sol"] < min_net:
            return 0.0
        if stats["buyers"] < min_buyers:
            return 0.0
        if stats["sell_ratio"] > PROBE_MAX_SELL_RATIO or stats["creator_sold"]:
            return 0.0
        return stats["net_sol"] * (1.0 + 0.1 * stats["buyers"])

    # ---------------- order plumbing ----------------
    def _place(self, orders, side, mint, amount, slippage):
        cid = "o%d" % self._next_id
        self._next_id += 1
        order = {"side": side, "client_id": cid, "mint": mint,
                 "max_slippage_bps": slippage,
                 "_lamports": amount if side == "buy" else 0}
        if side == "buy":
            order["quote_lamports"] = str(amount)
        else:
            order["token_amount"] = str(amount)
        orders.append(order)
        self.pending[cid] = order
        self.pending_mints[mint] = self.pending_mints.get(mint, 0) + 1
        return order

    def _buy(self, orders, curve, lamports, free):
        """Place a buy; returns lamports committed including the tx fee."""
        amount = min(lamports, self.buy_cap(curve), free - self.tx_fee)
        if amount < PROBE_LAMPORTS or len(orders) >= self.max_orders:
            return 0
        self._place(orders, "buy", curve.mint, amount, BUY_SLIPPAGE_BPS)
        intent = self.intents.get(curve.mint)
        if intent is not None:
            intent.committed += amount
        return amount + self.tx_fee

    def _sell_all(self, orders, mint):
        holding = self.holdings.get(mint)
        if not holding or len(orders) >= self.max_orders:
            return False
        self._place(orders, "sell", mint, holding[0], SELL_SLIPPAGE_BPS)
        intent = self.intents.get(mint)
        if intent is not None:
            intent.exiting = True
        return True

    # ---------------- per-batch decision ----------------
    def decide(self, traded):
        orders = []
        free = self.free_cash()

        # 1) exits first: freeing a slot beats opening new risk
        for mint in sorted(self.holdings):
            curve = self.curves.get(mint)
            intent = self.intents.get(mint)
            if intent is None:
                intent = Intent("probe", self.slot)
                self.intents[mint] = intent
            pending_sides = {o["side"] for o in self.pending.values()
                             if o["mint"] == mint}
            if "sell" in pending_sides or "buy" in pending_sides:
                continue  # wait for in-flight orders to settle
            if intent.exiting:
                # leftover tokens after an exit fill: sell those too
                intent.exiting = False
                if curve is not None and not curve.complete:
                    self._sell_all(orders, mint)
                continue
            value = self.liquidation_sol(mint)
            cost = self.holdings[mint][1] / LAMPORTS
            if value > intent.peak_value:
                intent.peak_value = value
            held = self.slot - intent.entry_slot
            reason = False
            if cost > 0:
                ratio = value / cost
                if intent.kind == "probe":
                    reason = (ratio >= 1.0 + PROBE_TAKE_PROFIT
                              or ratio <= 1.0 - PROBE_STOP
                              or held >= PROBE_MAX_HOLD)
                else:
                    if ratio <= 1.0 - MOM_STOP or ratio >= 1.0 + MOM_TAKE_PROFIT:
                        reason = True
                    elif (intent.peak_value >= cost * (1.0 + MOM_TRAIL_ARM)
                          and value <= intent.peak_value * (1.0 - MOM_TRAIL)):
                        reason = True
                    elif held >= (MOM_HOLD_EXTEND if ratio >= 1.20 else MOM_MAX_HOLD):
                        reason = True
                    elif (curve is not None and ratio < 1.08
                          and self.net_flow_sol(curve, 20) < MOM_FADE_NET_SOL):
                        reason = True
            if reason and curve is not None and not curve.complete:
                self._sell_all(orders, mint)

        # 2) new momentum entries, strongest signal first
        mom_open = sum(1 for i in self.intents.values() if i.kind == "mom")
        halted = self.equity_sol() < self.start_cash / LAMPORTS - EQUITY_HALT_SOL
        if not halted and self.mom_entries < MOM_MAX_ENTRIES:
            ranked = []
            for mint in dict.fromkeys(traded):
                if mint in self.entered or mint in self.intents or mint in self.holdings:
                    continue
                curve = self.curves.get(mint)
                if curve is None:
                    continue
                score = self.momentum_score(curve)
                if score > 0 and self.buy_cap(curve) >= MOM_STAKE_LAMPORTS:
                    ranked.append((-score, mint))
            ranked.sort()
            for _neg_score, mint in ranked:
                if mom_open >= MOM_MAX_OPEN or self.committed_count() >= self.max_open:
                    break
                if self.exposure_lamports() + MOM_STAKE_LAMPORTS > MAX_EXPOSURE_LAMPORTS:
                    break
                if len(orders) >= self.max_orders:
                    break
                curve = self.curves[mint]
                self.intents[mint] = Intent("mom", self.slot)
                spent = self._buy(orders, curve, MOM_STAKE_LAMPORTS, free)
                if spent == 0:
                    del self.intents[mint]
                    continue
                free -= spent
                self.entered.add(mint)
                self.mom_entries += 1
                mom_open += 1

        # 3) guardrail probe on the healthiest fresh inflow available
        # momentum round trips count toward the bar too, so probes only
        # top up what the momentum sleeve has not already covered
        covered = self.round_tripped | set(self.intents)
        if (len(covered) < PROBE_TARGET_COINS
                and self.probe_attempts < PROBE_MAX_ATTEMPTS
                and self.slot - self.last_probe_slot >= PROBE_GAP_SLOTS
                and self.committed_count() < self.max_open
                and len(orders) < self.max_orders):
            best = None
            for mint in dict.fromkeys(traded):
                if (mint in self.entered or mint in self.intents
                        or mint in self.holdings or mint in self.round_tripped):
                    continue
                curve = self.curves.get(mint)
                if curve is None:
                    continue
                score = self.probe_score(curve)
                if score > 0 and (best is None or (score, mint) > best[0]):
                    best = ((score, mint), curve)
            if best is not None:
                curve = best[1]
                self.intents[curve.mint] = Intent("probe", self.slot)
                spent = self._buy(orders, curve, PROBE_LAMPORTS, free)
                if spent == 0:
                    del self.intents[curve.mint]
                else:
                    free -= spent
                    self.entered.add(curve.mint)
                    self.probe_attempts += 1
                    self.last_probe_slot = self.slot

        return [{k: v for k, v in order.items() if not k.startswith("_")}
                for order in orders[: self.max_orders]]


def run(stdin=None, stdout=None):
    src = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    bot = None
    for line in src:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/replay/v2":
                raise ValueError("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise ValueError("batch before hello")
            orders = bot.decide(bot.apply_batch(msg))
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return bot
    return bot


if __name__ == "__main__":
    run()
