import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import bot
from bind import bind_nonce


class NonceTests(unittest.TestCase):
    def test_independent_vector(self):
        parts = ["makefun predicted bind v1", "predicted-crypto-race-01", "account-test", "agent-test"]
        digest = hashlib.sha256("\n".join(parts).encode("utf-8")).digest()
        expected = "mf1:" + base64.b32encode(digest).decode("ascii").rstrip("=").lower()[:40]
        self.assertEqual(bind_nonce(*parts[1:]), expected)
        self.assertRegex(expected, r"^mf1:[a-z2-7]{40}$")

    def test_nonce_separates_accounts(self):
        self.assertNotEqual(bind_nonce("race", "a", "agent"), bind_nonce("race", "b", "agent"))


class StrategyTests(unittest.TestCase):
    def test_tag(self):
        self.assertEqual(bot.order_tag("abcdef12", 17), "mf1.abcdef12.17")
        for commit, counter in [("bad", 1), ("ABCDEF12", 1), ("abcdef12", 0)]:
            with self.assertRaises(ValueError):
                bot.order_tag(commit, counter)

    def test_counter_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertEqual(bot.State(path).next_tag("abcdef12"), "mf1.abcdef12.1")
            self.assertEqual(bot.State(path).next_tag("abcdef12"), "mf1.abcdef12.2")

    def test_rising_then_falling(self):
        ema = None
        for price in range(100, 160):
            ema = bot.update_ema(ema, price)
        self.assertEqual(bot.ema_signal(ema), "buy")
        for price in range(160, 80, -1):
            ema = bot.update_ema(ema, price)
        self.assertEqual(bot.ema_signal(ema), "sell")

    def test_warmup_and_deadband(self):
        self.assertEqual(bot.ema_signal({"samples": 20, "fast": 200, "slow": 100}), "hold")
        self.assertEqual(bot.ema_signal({"samples": 21, "fast": 100.04, "slow": 100}), "hold")
        ema = None
        for _ in range(30):
            ema = bot.update_ema(ema, 100)
        self.assertEqual(bot.ema_signal(ema), "hold")

    def test_invalid_price(self):
        for value in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                bot.update_ema(None, value)

    def test_pacing_projection(self):
        start = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
        end = start + timedelta(hours=22.5)
        halfway = start + (end - start) / 2
        self.assertTrue(bot.behind_pace(7, halfway, start, end))
        self.assertFalse(bot.behind_pace(8, halfway, start, end))
        self.assertTrue(bot.behind_pace(0, start, start, end))
        self.assertFalse(bot.behind_pace(16, halfway, start, end))
        self.assertFalse(bot.behind_pace(0, end, start, end))
        self.assertFalse(bot.behind_pace(0, start - timedelta(seconds=1), start, end))

    def test_utc_requires_timezone(self):
        with self.assertRaises(ValueError):
            bot.timestamp("2026-12-23T11:15:00")
        self.assertEqual(bot.timestamp("2026-12-23T11:15:00Z").tzinfo, timezone.utc)


class TradingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = bot.State(Path(self.temp.name) / "state.json")
        self.start = bot.timestamp("2026-12-22T12:00:00Z")
        self.deadline = bot.timestamp("2026-12-23T10:30:00Z")
        self.flatten = bot.timestamp("2026-12-23T11:15:00Z")
        self.now = self.start + timedelta(hours=1)
        self.venue = FakeVenue()
        self.trader = bot.Trader(self.venue, self.state, "abcdef12", self.start, self.deadline, self.flatten)
        self.quotes = patch("bot.prices", return_value={"BTC-USD": 100000, "ETH-USD": 3000, "SOL-USD": 150})
        self.quotes.start()
        self.addCleanup(self.quotes.stop)

    def test_pacing_buy(self):
        self.trader.cycle(self.now)
        order = self.venue.orders[0]
        self.assertEqual(order["client_order_id"], "mf1.abcdef12.1")
        self.assertEqual(order["side"], "buy")
        self.assertAlmostEqual(float(order["quantity"]) * 100000, 250)
        self.assertEqual(order["asset_class"], "crypto")
        self.assertEqual(order["time_in_force"], "gtc")
        self.assertIsInstance(order["quantity"], str)
        self.assertNotIn("e", order["quantity"].lower())

    def test_pacing_sell_after_three_minutes(self):
        self.trader.cycle(self.now)
        pending = self.state.data["pending"]
        pending["sent_at"] = self.now.isoformat()
        bought_at = self.now
        self.venue.inventory = {"BTC-USD": pending["quantity"]}
        self.venue.history = [{"id": "f1", "client_order_id": pending["tag"], "quantity": pending["quantity"]}]
        self.trader.cycle(bought_at + timedelta(seconds=181))
        self.assertEqual(self.venue.orders[-1]["side"], "sell")
        self.assertEqual(float(self.venue.orders[-1]["quantity"]), pending["quantity"])

    def test_drawdown_prevents_opening(self):
        self.state.data["initial_equity"] = 100000
        self.venue.equity = 97000
        self.trader.cycle(self.now)
        self.assertEqual(self.venue.orders, [])

    def test_small_account_cannot_pace_above_limit(self):
        self.venue.equity = 4000
        self.trader.cycle(self.now)
        self.assertEqual(self.venue.orders, [])

    def test_pacing_respects_total_limit(self):
        self.venue.equity = 10000
        self.venue.inventory = {"ETH-USD": 0.4}
        self.trader.cycle(self.now)
        self.assertEqual(self.venue.orders, [])

    def test_flatten_does_not_need_feed(self):
        self.venue.inventory = {"ETH-USD": 0.5}
        with patch("bot.prices", side_effect=RuntimeError("feed offline")):
            self.trader.cycle(self.flatten)
        self.assertEqual(self.venue.orders[0]["side"], "sell")
        self.assertEqual(float(self.venue.orders[0]["quantity"]), 0.5)

    def test_invalid_order_quantity_does_not_consume_counter(self):
        for quantity in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.trader.submit("BTC-USD", "buy", quantity, "pace_buy")
        self.assertEqual(self.state.data["counter"], 0)
        self.assertEqual(self.venue.orders, [])

    def test_state_loaded_only_after_lock(self):
        events = []
        original = bot.State

        def load_state(path):
            events.append("load")
            return original(path)

        env = {"CT_API_KEY": "offline-test-placeholder", "RACE_COMMIT8": "abcdef12",
               "BOT_STATE_FILE": str(self.state.path),
               "RACE_START_UTC": "2000-01-01T00:00:00Z",
               "PACE_DEADLINE_UTC": "2000-01-01T01:00:00Z",
               "FLATTEN_AT_UTC": "2000-01-01T02:00:00Z",
               "EXIT_AT_UTC": "2000-01-01T03:00:00Z"}
        with patch.dict(os.environ, env, clear=True), \
                patch("fcntl.flock", side_effect=lambda *args: events.append("lock")), \
                patch("bot.State", side_effect=load_state), \
                patch("bot.request_json", side_effect=AssertionError("Network is forbidden")):
            bot.main()
        self.assertEqual(events, ["lock", "load"])

    def test_uncertain_order_blocks_retries(self):
        self.venue.fail = True
        with self.assertRaises(RuntimeError):
            self.trader.submit("BTC-USD", "buy", 0.001, "pace_buy")
        restored = bot.State(self.state.path)
        self.assertEqual(restored.data["counter"], 1)
        self.assertIsNotNone(restored.data["pending"])
        with self.assertRaises(RuntimeError):
            self.trader.submit("BTC-USD", "buy", 0.001, "pace_buy")
        self.assertEqual(len(self.venue.orders), 1)


class FakeVenue:
    def __init__(self):
        self.equity = 100000
        self.inventory = {}
        self.history = []
        self.orders = []
        self.fail = False

    def account(self):
        return self.equity

    def positions(self):
        return self.inventory

    def fills(self, since, until):
        return self.history

    def place(self, payload):
        self.orders.append(payload)
        if self.fail:
            raise RuntimeError("connection lost")
        return {"status": "accepted"}


class FeedTests(unittest.TestCase):
    def test_kraken_primary(self):
        response = {"error": [], "result": {"XXBTZUSD": {"c": ["100000"]},
                                             "XETHZUSD": {"c": ["3000"]},
                                             "SOLUSD": {"c": ["150"]}}}
        with patch("bot.request_json", return_value=response) as request:
            self.assertEqual(bot.prices()["BTC-USD"], 100000)
            self.assertEqual(request.call_count, 1)

    def test_yahoo_fallback(self):
        response = {"chart": {"result": [{"indicators": {"quote": [{"close": [100, None, 101]}]}}]}}
        with patch("bot.request_json", side_effect=[RuntimeError("offline"), response, response, response]):
            self.assertEqual(bot.prices(), dict.fromkeys(bot.SYMBOLS, 101))


class SandboxTests(unittest.TestCase):
    def test_exact_copy_under_isolated_path_flags(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "main.py").write_bytes((Path(__file__).resolve().parents[1] / "main.py").read_bytes())
            content = b'{"receipt": "test-only"}\r\n  '
            (root / "PREDICTED.json").write_bytes(content)
            output = root / "nested" / "output"
            env = dict(os.environ, MAKEFUN_OUTPUT_DIR=str(output))
            completed = subprocess.run([sys.executable, "-P", "-s", str(root / "main.py")],
                                       env=env, capture_output=True, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual((output / "PREDICTED.json").read_bytes(), content)
            subprocess.run([sys.executable, "-P", "-s", str(root / "main.py")], env=env, check=True)
            self.assertEqual((output / "PREDICTED.json").read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
