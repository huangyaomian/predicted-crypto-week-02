"""Offline stdlib-unittest suite for Quiet Basis Crypto. No network, no key."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "python"))
import bot  # noqa: E402

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
DEADLINE = bot.parse_iso("2027-01-04T21:54:00Z")
EQ = 100_000.0


def sig(sym="BTC-USD", price=100.0, z=0.0, vol=0.02):
    return bot.Signal(sym, price, price, price, price, z, vol)


def state(now=NOW, equity=EQ):
    st = bot.fresh_state(now.timestamp())
    bot.sync_bookkeeping(st, now, equity, {})
    return st


def pos(qty, avg=100.0):
    return bot.Position(qty=qty, qty_text=str(qty), avg_cost=avg)


class SignalTests(unittest.TestCase):
    def candles(self, n=200, base=100.0, dip=0.0):
        closes = []
        for h in range(n):
            slide = 1.0 - dip * max(0, h - (n - 13)) / 12.0
            closes.append(base * (1 + 0.001 * ((h % 5) - 2)) * slide)
        return closes, list(closes), [10.0] * n

    def test_flat_market_z_near_zero(self):
        c, v, vol = self.candles()
        s = bot.compute_signal("BTC-USD", c, v, vol, c[-1])
        self.assertIsNotNone(s)
        self.assertLess(abs(s.z), 1.0)

    def test_dip_gives_negative_z(self):
        c, v, vol = self.candles(dip=0.05)
        s = bot.compute_signal("BTC-USD", c, v, vol, c[-1])
        self.assertLess(s.z, -1.0)
        self.assertLess(s.price, s.anchor)

    def test_short_history_returns_none(self):
        c, v, vol = self.candles(n=20)
        self.assertIsNone(bot.compute_signal("BTC-USD", c, v, vol, c[-1]))

    def test_desired_rungs_thresholds(self):
        self.assertEqual(bot.desired_rungs(-0.5), 0)
        self.assertEqual(bot.desired_rungs(-1.0), 1)
        self.assertEqual(bot.desired_rungs(-1.8), 2)
        self.assertEqual(bot.desired_rungs(-3.0), 3)

    def test_ema_and_stdev(self):
        self.assertAlmostEqual(bot.ema([10.0] * 50, 48), 10.0)
        self.assertEqual(bot.stdev([5.0]), 0.0)
        self.assertGreater(bot.stdev([1.0, 3.0]), 0.0)

    def test_floor_qty(self):
        self.assertEqual(bot.floor_qty(1.23456789), "1.234567")
        self.assertEqual(bot.floor_qty(0.0000009), "0.000000")


class LadderTests(unittest.TestCase):
    def test_first_rung_buy_size(self):
        intents = bot.decide(NOW, DEADLINE, EQ, {}, {"BTC-USD": sig(z=-1.2)}, state())
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].side, "buy")
        self.assertAlmostEqual(intents[0].notional, EQ * 0.02)

    def test_no_buy_when_z_shallow(self):
        intents = bot.decide(NOW, DEADLINE, EQ, {}, {"BTC-USD": sig(z=-0.9)}, state())
        self.assertEqual(intents, [])

    def test_high_vol_blocks_buy(self):
        intents = bot.decide(NOW, DEADLINE, EQ, {},
                             {"BTC-USD": sig(z=-2.0, vol=0.09)}, state())
        self.assertEqual(intents, [])

    def test_rung_spacing_time_gate(self):
        st = state()
        st["symbols"]["BTC-USD"] = {"rungs": 1, "last_buy_ts": NOW.timestamp() - 3600,
                                    "last_buy_px": 100.0, "entry_px": 100.0,
                                    "trimmed": False}
        intents = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(20)},
                             {"BTC-USD": sig(price=97.0, z=-2.0)}, st)
        self.assertEqual([i for i in intents if i.side == "buy"], [])

    def test_rung_spacing_price_gate(self):
        st = state()
        st["symbols"]["BTC-USD"] = {"rungs": 1,
                                    "last_buy_ts": NOW.timestamp() - 7 * 3600,
                                    "last_buy_px": 100.0, "entry_px": 100.0,
                                    "trimmed": False}
        intents = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(20)},
                             {"BTC-USD": sig(price=99.7, z=-2.0)}, st)
        self.assertEqual([i for i in intents if i.side == "buy"], [])

    def test_second_rung_after_gap_and_drop(self):
        st = state()
        st["symbols"]["BTC-USD"] = {"rungs": 1,
                                    "last_buy_ts": NOW.timestamp() - 7 * 3600,
                                    "last_buy_px": 100.0, "entry_px": 100.0,
                                    "trimmed": False}
        intents = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(20)},
                             {"BTC-USD": sig(price=98.0, z=-2.0)}, st)
        buys = [i for i in intents if i.side == "buy"]
        self.assertEqual(len(buys), 1)
        self.assertAlmostEqual(buys[0].notional, EQ * 0.025)

    def test_max_three_rungs(self):
        st = state()
        st["symbols"]["BTC-USD"] = {"rungs": 3, "last_buy_ts": 0, "last_buy_px": 120.0,
                                    "entry_px": 110.0, "trimmed": False}
        intents = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(60, avg=110.0)},
                             {"BTC-USD": sig(price=108.0, z=-3.5)}, st)
        self.assertEqual([i for i in intents if i.side == "buy"], [])

    def test_gross_and_symbol_caps(self):
        # Already 24% gross in ETH; a BTC rung must fit in the remaining 1%.
        positions = {"ETH-USD": pos(240, avg=100.0)}
        signals = {"BTC-USD": sig(z=-1.5), "ETH-USD": sig("ETH-USD", z=-0.5)}
        intents = bot.decide(NOW, DEADLINE, EQ, positions, signals, state())
        buys = [i for i in intents if i.side == "buy"]
        self.assertEqual(len(buys), 1)
        self.assertLessEqual(buys[0].notional, EQ * 0.01 + 0.01)
        self.assertLessEqual(buys[0].notional, EQ * bot.ORDER_CAP)

    def test_apply_rung_updates_state(self):
        st = state()
        intent = bot.Intent("BTC-USD", "buy", notional=2000.0,
                            meta={"rung": 1, "price": 97.0})
        bot.apply_intent(st, intent, NOW)
        self.assertEqual(st["accepted_total"], 1)
        self.assertEqual(st["symbols"]["BTC-USD"]["rungs"], 1)
        self.assertEqual(st["symbols"]["BTC-USD"]["entry_px"], 97.0)


class ExitAndRiskTests(unittest.TestCase):
    def test_reverted_trim_sells_half_once(self):
        st = state()
        intents = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(40)},
                             {"BTC-USD": sig(z=-0.1)}, st)
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].side, "sell")
        self.assertAlmostEqual(intents[0].qty, 20.0)
        bot.apply_intent(st, intents[0], NOW)
        again = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(20)},
                           {"BTC-USD": sig(z=-0.1)}, st)
        self.assertEqual(again, [])

    def test_reverted_exit_sells_all_exact_qty(self):
        intents = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(40)},
                             {"BTC-USD": sig(z=0.4)}, state())
        self.assertEqual(intents[0].qty_text, "40")

    def test_stop_loss_sells_all(self):
        intents = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(40, avg=100.0)},
                             {"BTC-USD": sig(price=95.5, z=-2.0)}, state())
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].reason, "stop-loss")
        self.assertEqual(intents[0].qty, 40)

    def test_sell_never_exceeds_held(self):
        st = state()
        st["topup_pending"] = {"BTC-USD": 999.0}
        intents = bot.decide(NOW, DEADLINE, EQ, {"BTC-USD": pos(3)},
                             {"BTC-USD": sig(z=-0.5)}, st)
        for i in intents:
            if i.side == "sell":
                self.assertLessEqual(i.qty, 3)

    def test_daily_loss_trims_and_blocks_buys(self):
        st = state()
        st["day_start_equity"] = EQ  # today started at 100k, now -0.6%
        intents = bot.decide(NOW, DEADLINE, EQ * 0.994,
                             {"BTC-USD": pos(40)},
                             {"BTC-USD": sig(z=-2.0), "ETH-USD": sig("ETH-USD", z=-2.0)},
                             st)
        self.assertTrue(intents)
        self.assertTrue(all(i.side == "sell" for i in intents))
        self.assertEqual(intents[0].reason, "daily-loss-trim")

    def test_drawdown_halve_once(self):
        st = state()
        st["peak_equity"] = EQ
        st["day_start_equity"] = EQ * 0.975  # isolate drawdown from daily loss
        intents = bot.decide(NOW, DEADLINE, EQ * 0.975, {"BTC-USD": pos(40)},
                             {"BTC-USD": sig(z=-0.5)}, st)
        self.assertEqual(intents[0].reason, "dd-halve")
        self.assertAlmostEqual(intents[0].qty, 20.0)
        bot.apply_intent(st, intents[0], NOW)
        again = bot.decide(NOW, DEADLINE, EQ * 0.975, {"BTC-USD": pos(20)},
                           {"BTC-USD": sig(z=-0.5)}, st)
        self.assertEqual([i for i in again if i.reason == "dd-halve"], [])

    def test_drawdown_flatten_and_halt(self):
        st = state()
        st["peak_equity"] = EQ
        intents = bot.decide(NOW, DEADLINE, EQ * 0.96, {"BTC-USD": pos(40)},
                             {"BTC-USD": sig(z=-0.5)}, st)
        self.assertEqual(intents[0].reason, "dd-flatten")
        self.assertEqual(intents[0].qty, 40)
        bot.apply_intent(st, intents[0], NOW)
        self.assertGreater(st["halt_until"], NOW.timestamp() + 23 * 3600)
        blocked = bot.decide(NOW + timedelta(hours=1), DEADLINE, EQ * 0.96, {},
                             {"BTC-USD": sig(z=-2.0)}, st)
        self.assertEqual([i for i in blocked if i.side == "buy"], [])

    def test_halt_blocks_ladder_buys(self):
        st = state()
        st["halt_until"] = NOW.timestamp() + 3600
        intents = bot.decide(NOW, DEADLINE, EQ, {}, {"BTC-USD": sig(z=-2.0)}, st)
        self.assertEqual(intents, [])


class WinddownAndTopupTests(unittest.TestCase):
    def test_no_strategy_buy_last_6h(self):
        now = DEADLINE - timedelta(hours=5)
        st = state(now)
        st["accepted_total"] = 16  # fills fine: nothing at all should happen
        intents = bot.decide(now, DEADLINE, EQ, {}, {"BTC-USD": sig(z=-2.0)}, st)
        self.assertEqual(intents, [])

    def test_winddown_staged_sell(self):
        now = DEADLINE - timedelta(hours=5)
        intents = bot.decide(now, DEADLINE, EQ, {"BTC-USD": pos(30)},
                             {"BTC-USD": sig(z=-0.5)}, state(now))
        sells = [i for i in intents if i.reason == "winddown"]
        self.assertEqual(len(sells), 1)
        self.assertAlmostEqual(sells[0].qty, 10.0)

    def test_final_flatten_inside_30min(self):
        now = DEADLINE - timedelta(minutes=20)
        intents = bot.decide(now, DEADLINE, EQ, {"BTC-USD": pos(30)},
                             {"BTC-USD": sig(z=-0.5)}, state(now))
        self.assertEqual(intents[0].reason, "final-flatten")
        self.assertEqual(intents[0].qty, 30)

    def test_no_orders_after_deadline(self):
        now = DEADLINE + timedelta(minutes=1)
        intents = bot.decide(now, DEADLINE, EQ, {"BTC-USD": pos(30)},
                             {"BTC-USD": sig(z=-2.0)}, state(now))
        self.assertEqual(intents, [])

    def test_topup_buys_when_fills_short_last_48h(self):
        now = DEADLINE - timedelta(hours=30)
        st = state(now)
        st["accepted_total"] = 10  # deficit 6 -> 3 round-trip legs
        signals = {s: sig(s, z=-0.2) for s in bot.DEFAULT_SYMBOLS}
        intents = bot.decide(now, DEADLINE, EQ, {}, signals, st)
        buys = [i for i in intents if i.reason == "topup-buy"]
        self.assertEqual(len(buys), 3)
        self.assertTrue(all(i.notional == bot.TOPUP_USD for i in buys))

    def test_no_topup_when_fills_met(self):
        now = DEADLINE - timedelta(hours=30)
        st = state(now)
        st["accepted_total"] = 16
        signals = {s: sig(s, z=-0.2) for s in bot.DEFAULT_SYMBOLS}
        self.assertEqual(bot.decide(now, DEADLINE, EQ, {}, signals, st), [])

    def test_no_topup_buy_inside_2h(self):
        now = DEADLINE - timedelta(hours=1, minutes=30)
        st = state(now)
        st["accepted_total"] = 4
        signals = {s: sig(s, z=-0.2) for s in bot.DEFAULT_SYMBOLS}
        intents = bot.decide(now, DEADLINE, EQ, {}, signals, st)
        self.assertEqual([i for i in intents if i.side == "buy"], [])

    def test_topup_sell_leg_next_tick(self):
        now = DEADLINE - timedelta(hours=29)
        st = state(now)
        st["accepted_total"] = 11
        st["topup_pending"] = {"BTC-USD": 6.0}
        intents = bot.decide(now, DEADLINE, EQ, {"BTC-USD": pos(6)},
                             {"BTC-USD": sig(z=-0.2)}, st)
        self.assertEqual(intents[0].reason, "topup-sell")
        bot.apply_intent(st, intents[0], now)
        self.assertEqual(st["topup_pending"], {})

    def test_no_topup_before_last_48h(self):
        now = DEADLINE - timedelta(hours=60)
        st = state(now)
        st["accepted_total"] = 0
        signals = {s: sig(s, z=-0.2) for s in bot.DEFAULT_SYMBOLS}
        self.assertEqual(bot.decide(now, DEADLINE, EQ, {}, signals, st), [])


class OrderAndTransportTests(unittest.TestCase):
    def test_build_buy_order_tagged(self):
        order = bot.build_order(bot.Intent("BTC-USD", "buy", notional=2000.0),
                                "abcd1234", 42)
        self.assertEqual(order["client_order_id"], "mf1.abcd1234.42")
        self.assertEqual(order["asset_class"], "crypto")
        self.assertEqual(order["notional"], "2000.00")
        self.assertEqual(order["time_in_force"], "gtc")
        self.assertNotIn("qty", order)

    def test_build_sell_order_qty_only(self):
        order = bot.build_order(
            bot.Intent("ETH-USD", "sell", qty=1.5, qty_text="1.500000"),
            "abcd1234", 43)
        self.assertEqual(order["qty"], "1.500000")
        self.assertNotIn("notional", order)

    def fake_runner(self, responses, calls):
        def run(argv, input=None, capture_output=True, text=True, timeout=None):
            calls.append((argv, input))
            body, code = responses.pop(0)
            return subprocess.CompletedProcess(argv, 0, stdout=f"{body}\n{code}",
                                               stderr="")
        return run

    def test_curl_key_in_stdin_config_not_argv(self):
        calls = []
        runner = self.fake_runner([('{"equity": 100000}', 200)], calls)
        doc = bot.curl_json("https://api.predicted.gg/v1/account",
                            api_key="sekret-key", retries=2, runner=runner,
                            sleep=lambda s: None)
        self.assertEqual(doc["equity"], 100000)
        argv, stdin = calls[0]
        self.assertNotIn("sekret-key", " ".join(argv))
        self.assertIn("sekret-key", stdin)
        self.assertIn("-K", argv)

    def test_get_retries_on_500(self):
        calls = []
        runner = self.fake_runner([("err", 500), ('{"ok": true}', 200)], calls)
        doc = bot.curl_json("https://x.test/v1/account", retries=2,
                            runner=runner, sleep=lambda s: None)
        self.assertTrue(doc["ok"])
        self.assertEqual(len(calls), 2)

    def test_post_single_shot_no_retry(self):
        calls = []
        runner = self.fake_runner([("err", 500)], calls)
        with self.assertRaises(RuntimeError):
            bot.curl_json("https://x.test/v1/orders", method="POST",
                          payload={"a": 1}, api_key="k", retries=0,
                          runner=runner, sleep=lambda s: None)
        self.assertEqual(len(calls), 1)

    def test_client_error_not_retried(self):
        calls = []
        runner = self.fake_runner([("bad", 400), ('{"ok": true}', 200)], calls)
        with self.assertRaises(RuntimeError):
            bot.curl_json("https://x.test/v1/account", retries=2,
                          runner=runner, sleep=lambda s: None)
        self.assertEqual(len(calls), 1)

    def test_parse_account_and_positions(self):
        self.assertEqual(bot.parse_account({"equity": "123.5"}), 123.5)
        self.assertEqual(bot.parse_account({}), 0.0)
        positions = bot.parse_positions({"items": [
            {"symbol": "BTC-USD", "qty": "0.5", "avg_cost": "90000"},
            {"symbol": "ETH-USD", "qty": "2", "cost_basis": "7000"},
        ]})
        self.assertEqual(positions["BTC-USD"].avg_cost, 90000.0)
        self.assertEqual(positions["ETH-USD"].avg_cost, 3500.0)


class StateAndSandboxTests(unittest.TestCase):
    def test_state_roundtrip_and_seq_floor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            st = bot.fresh_state(NOW.timestamp())
            st["accepted_total"] = 7
            bot.save_state(path, st)
            loaded = bot.load_state(path, NOW.timestamp() + 100)
            self.assertEqual(loaded["accepted_total"], 7)
            self.assertGreaterEqual(loaded["seq"], int(NOW.timestamp()) + 100)

    def test_sync_resets_flat_symbol_ladder(self):
        st = state()
        st["symbols"]["BTC-USD"] = {"rungs": 2, "last_buy_ts": 1, "last_buy_px": 1,
                                    "entry_px": 1, "trimmed": True}
        bot.sync_bookkeeping(st, NOW, EQ, {})
        self.assertEqual(st["symbols"]["BTC-USD"]["rungs"], 0)

    def test_dry_run_tick_no_network(self):
        cfg = bot.Config(dry_run=True, commit8="abcd1234")
        intents = bot.run_tick(cfg, now=NOW)  # would explode if it hit network
        self.assertTrue(any(i.side == "buy" for i in intents))

    def test_sandbox_copy_byte_identical(self):
        spec = importlib.util.spec_from_file_location("sandbox_main", ROOT / "main.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "output"
            env = {"MAKEFUN_BOT_DIR": str(ROOT), "MAKEFUN_OUTPUT_DIR": str(out)}
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                self.assertEqual(module.main(), 0)
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            self.assertEqual((out / "PREDICTED.json").read_bytes(),
                             (ROOT / "PREDICTED.json").read_bytes())

    def test_predicted_json_shape(self):
        doc = json.loads((ROOT / "PREDICTED.json").read_text())
        self.assertEqual(doc["handle"], "quiet-basis-crypto-5dpf")
        self.assertIn("order", doc)
        self.assertIn("receipt", doc)

    def test_config_rejects_perp_symbols(self):
        old = dict(os.environ)
        os.environ.update({"DRY_RUN": "1", "TRADE_SYMBOLS": "BTC-PERP.HYPERLIQUID"})
        try:
            with self.assertRaises(RuntimeError):
                bot.config_from_env()
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_default_deadline(self):
        self.assertEqual(bot.DEFAULT_DEADLINE_ISO, "2027-01-04T21:54:00Z")


if __name__ == "__main__":
    unittest.main()
