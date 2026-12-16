"""Synthetic tests: signal filters, exits, probes, caps, wire protocol.

Run: python3 -m unittest test_main -v
"""

import io
import json
import unittest

import main

MINT = "A" * 32
MINT2 = "B" * 32
CREATOR = "C" * 32


def hello():
    return {
        "type": "hello", "protocol": "agent-fun/replay/v2", "seed": "7",
        "capital": {"lamports": "10000000000"},
        "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                 "max_orders_per_batch": 16, "shorts": False, "leverage": False},
        "latency_slots": 2,
        "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                 "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
                 "failed_tx_bps": 200},
    }


def trade(mint, slot, is_buy, sol_lamports, vq, vt, real_q, user=CREATOR):
    return {"event": "TradeEvent", "mint": mint, "slot": slot, "is_buy": is_buy,
            "sol_amount": str(sol_lamports), "quote_amount": str(sol_lamports),
            "user": user, "virtual_quote_reserves": str(vq),
            "virtual_token_reserves": str(vt), "real_quote_reserves": str(real_q)}


def create(mint, slot):
    return {"event": "CreateEvent", "mint": mint, "slot": slot, "creator": CREATOR,
            "virtual_quote_reserves": str(30 * main.LAMPORTS),
            "virtual_token_reserves": str(10 ** 15)}


def batch(seq, slot, events=(), fills=(), positions=(), cash=10 * main.LAMPORTS):
    return {"type": "batch", "seq": seq, "slot": slot, "events": list(events),
            "marks": [], "fills": list(fills),
            "account": {"cash_lamports": str(cash), "positions": list(positions)}}


def momentum_bot():
    """Mature curve, 24 growing buys from 24 wallets, price +~19%."""
    bot = main.Bot(hello())
    bot.apply_batch(batch(0, 1000, [create(MINT, 0)]))
    events = []
    for i in range(24):
        slot = 1455 + i * 2
        vq = int((30 + i * 0.25) * main.LAMPORTS)
        events.append(trade(MINT, slot, True, int((0.40 + i * 0.02) * main.LAMPORTS),
                            vq, 10 ** 15, 12 * main.LAMPORTS,
                            user=chr(ord("D") + i) * 32))
    traded = bot.apply_batch(batch(1, 1500, events))
    return bot, traded


class SignalTests(unittest.TestCase):
    def test_momentum_entry_is_one_fixed_stake(self):
        bot, traded = momentum_bot()
        orders = bot.decide(traded)
        buys = [o for o in orders if o["side"] == "buy" and o["mint"] == MINT]
        self.assertEqual(len(buys), 1)
        self.assertEqual(int(buys[0]["quote_lamports"]), main.MOM_STAKE_LAMPORTS)
        self.assertEqual(bot.intents[MINT].kind, "mom")

    def test_fresh_curve_is_ignored(self):
        bot = main.Bot(hello())
        bot.apply_batch(batch(0, 100, [create(MINT, 90)]))
        events = [trade(MINT, 95 + i, True, main.LAMPORTS // 2,
                        int((30 + i) * main.LAMPORTS), 10 ** 15, 12 * main.LAMPORTS,
                        user=chr(ord("D") + i) * 32) for i in range(6)]
        bot.apply_batch(batch(1, 110, events))
        self.assertEqual(bot.momentum_score(bot.curves[MINT]), 0.0)

    def test_single_whale_flow_is_rejected(self):
        bot = main.Bot(hello())
        bot.apply_batch(batch(0, 1000, [create(MINT, 0)]))
        events = [trade(MINT, 1460 + i * 2, True, main.LAMPORTS // 2,
                        int((30 + i * 0.4) * main.LAMPORTS), 10 ** 15,
                        12 * main.LAMPORTS) for i in range(20)]  # one wallet
        bot.apply_batch(batch(1, 1500, events))
        self.assertEqual(bot.momentum_score(bot.curves[MINT]), 0.0)

    def test_creator_selling_is_rejected(self):
        bot, _traded = momentum_bot()
        dump = trade(MINT, 1499, False, main.LAMPORTS // 10,
                     int(35.7 * main.LAMPORTS), 10 ** 15, 12 * main.LAMPORTS,
                     user=CREATOR)
        bot.apply_batch(batch(2, 1500, [dump]))
        self.assertEqual(bot.momentum_score(bot.curves[MINT]), 0.0)

    def test_buy_never_exceeds_one_percent_cap(self):
        bot, traded = momentum_bot()
        for order in bot.decide(traded):
            if order["side"] == "buy":
                self.assertLessEqual(int(order["quote_lamports"]), 116_400_000)


class ExitTests(unittest.TestCase):
    def _held_bot(self, vq_sol, slot=1300, cost_sol=0.06, tokens=2 * 10 ** 12):
        bot = main.Bot(hello())
        bot.apply_batch(batch(0, 1000, [create(MINT, 0)]))
        bot.intents[MINT] = main.Intent("mom", 1200)
        event = trade(MINT, slot, True, 1000, int(vq_sol * main.LAMPORTS),
                      10 ** 15, 12 * main.LAMPORTS)
        pos = {"mint": MINT, "token_amount": str(tokens),
               "cost_lamports": str(int(cost_sol * main.LAMPORTS))}
        traded = bot.apply_batch(batch(1, slot, [event], positions=[pos]))
        return bot, traded

    def test_stop_loss_sells_everything(self):
        # liquidation ~= 30 * 2e12/1.002e15 ~= 0.059 SOL before fees, below
        # the -4.5% stop against 0.06 SOL cost once fees are deducted
        bot, traded = self._held_bot(28)
        sells = [o for o in bot.decide(traded) if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["token_amount"], str(2 * 10 ** 12))

    def test_take_profit_sells(self):
        bot, traded = self._held_bot(60)  # liquidation ~0.118 SOL vs 0.06
        sells = [o for o in bot.decide(traded) if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)

    def test_healthy_position_is_held(self):
        bot, traded = self._held_bot(33)  # liquidation ~0.065 SOL, up ~8%
        bot.intents[MINT].peak_value = 0.066
        sells = [o for o in bot.decide(traded) if o["side"] == "sell"]
        self.assertEqual(sells, [])


class ProbeTests(unittest.TestCase):
    def _probe_bot(self):
        bot = main.Bot(hello())
        bot.apply_batch(batch(0, 1000, [create(MINT2, 0)]))
        events = []
        for i in range(18):
            events.append(trade(MINT2, 1450 + i * 3, True, main.LAMPORTS // 3,
                                int((40 + i * 0.2) * main.LAMPORTS), 10 ** 15,
                                20 * main.LAMPORTS, user=chr(ord("D") + i) * 32))
        traded = bot.apply_batch(batch(1, 1500, events))
        return bot, traded

    def test_probe_size_is_just_above_guardrail_bar(self):
        bot, traded = self._probe_bot()
        orders = bot.decide(traded)
        probes = [o for o in orders if o["mint"] == MINT2 and o["side"] == "buy"]
        self.assertEqual(len(probes), 1)
        self.assertEqual(int(probes[0]["quote_lamports"]), 10_500_000)
        self.assertEqual(bot.intents[MINT2].kind, "probe")

    def test_probe_round_trip_counts_toward_guardrail(self):
        bot, traded = self._probe_bot()
        buy = [o for o in bot.decide(traded) if o["side"] == "buy"][0]
        fill = {"client_id": buy["client_id"], "mint": MINT2, "side": "buy",
                "status": "filled", "quote_lamports": "10500000",
                "token_amount": "250000000000"}
        pos = {"mint": MINT2, "token_amount": "250000000000",
               "cost_lamports": "10500000"}
        # still inside the short hold: no instant sell
        traded = bot.apply_batch(batch(2, 1503, [], fills=[fill], positions=[pos]))
        self.assertEqual([o for o in bot.decide(traded) if o["side"] == "sell"], [])
        # after the 300-slot time stop the probe is sold in full
        traded = bot.apply_batch(batch(3, 1850, [], positions=[pos]))
        sells = [o for o in bot.decide(traded) if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        fill = {"client_id": sells[0]["client_id"], "mint": MINT2, "side": "sell",
                "status": "filled", "quote_lamports": "10000000",
                "token_amount": "250000000000"}
        bot.apply_batch(batch(4, 1853, [], fills=[fill], positions=[]))
        self.assertIn(MINT2, bot.round_tripped)


class ProtocolTests(unittest.TestCase):
    def test_hello_batch_done_smoke(self):
        lines = [hello(), batch(0, 1000, [create(MINT, 0)]),
                 batch(1, 1001, []),
                 {"type": "done", "seq": 2, "reason": "end_of_data",
                  "account": {"cash_lamports": "10000000000", "positions": []}}]
        out = io.StringIO()
        main.run(io.StringIO("\n".join(json.dumps(x) for x in lines)), out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["seq"] for r in replies], [0, 1])
        self.assertTrue(all(r["type"] == "reply" for r in replies))
        self.assertTrue(all(len(r["orders"]) <= 16 for r in replies))

    def test_deterministic_replies(self):
        def once():
            bot, traded = momentum_bot()
            return json.dumps(bot.decide(traded), sort_keys=True)
        self.assertEqual(once(), once())


if __name__ == "__main__":
    unittest.main()
