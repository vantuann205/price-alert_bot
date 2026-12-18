import asyncio
import os
import re
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ["BOT_TOKEN"] = "123456:TEST_TOKEN"
os.environ["CHAT_ID"] = "1"

import bot


class AlertTests(unittest.TestCase):
    def setUp(self):
        bot.price_state.clear()
        bot.candle_state.clear()

    def test_no_real_telegram_token_in_source(self):
        source = Path("bot.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\d{8,}:[A-Za-z0-9_-]{30,}", source))

    def test_engulfing_scan_is_btc_only(self):
        self.assertEqual(list(bot.TV_SYMBOLS), ["BTC"])

    def test_all_requested_symbols_have_expected_steps(self):
        self.assertEqual(
            {symbol: config["step"] for symbol, config in bot.SYMBOLS.items()},
            {"BTC": 1000, "ETH": 100, "SUI": 0.02, "SOL": 1, "HYPE": 1},
        )

    def test_alerts_use_absolute_round_levels_for_all_coins(self):
        examples = {
            "BTC": (82900, 83100, [83000]),
            "ETH": (2490, 2510, [2500]),
            "SUI": (1.09, 1.11, [1.1]),
            "SOL": (115.4, 116.6, [116]),
            "HYPE": (87.8, 90.2, [88, 89, 90]),
        }

        for symbol, (previous, current, expected) in examples.items():
            alerts = bot.build_alert_messages(
                symbol,
                bot.SYMBOLS[symbol]["step"],
                previous,
                current,
            )
            self.assertEqual([alert["level"] for alert in alerts], expected, msg=symbol)

    def test_downward_alerts_use_absolute_round_levels(self):
        alerts = bot.build_alert_messages("BTC", 1000, 84100, 81900)
        self.assertEqual([alert["level"] for alert in alerts], [84000, 83000, 82000])

        alerts = bot.build_alert_messages("HYPE", 1, 90.2, 87.8)
        self.assertEqual([alert["level"] for alert in alerts], [90, 89, 88])

    def test_exact_level_is_not_alerted_until_price_leaves_it(self):
        self.assertEqual(bot.build_alert_messages("BTC", 1000, 82900, 83000), [])
        self.assertEqual(bot.build_alert_messages("BTC", 1000, 83100, 83000), [])
        self.assertEqual(
            [alert["level"] for alert in bot.build_alert_messages("BTC", 1000, 83000, 83100)],
            [83000],
        )
        self.assertEqual(
            [alert["level"] for alert in bot.build_alert_messages("BTC", 1000, 83000, 82900)],
            [83000],
        )
        self.assertEqual(
            [
                alert["level"]
                for alert in bot.build_alert_messages("BTC", 1000, 83000, 83001, "up")
            ],
            [83000],
        )

    def test_continuing_direction_does_not_repeat_sent_level(self):
        up = bot.build_alert_messages("SOL", 1, 116, 116.6, "up", True)
        down = bot.build_alert_messages("SOL", 1, 116, 115.4, "down", True)
        self.assertEqual([alert["level"] for alert in up], [])
        self.assertEqual([alert["level"] for alert in down], [])

    def test_alert_messages_have_vietnamese_direction_icons(self):
        up = bot.build_alert_messages("SOL", 1, 115.4, 116.6)
        down = bot.build_alert_messages("SOL", 1, 116.6, 115.4)

        self.assertIn("🟢 SOL đã vượt qua mốc $116!", up[0]["message"])
        self.assertIn("🔴 SOL đã giảm dưới mốc $116!", down[0]["message"])
        self.assertNotIn("⬆️", up[0]["message"])
        self.assertNotIn("⬇️", down[0]["message"])
        self.assertIn("Giá hiện tại:", up[0]["message"])

    def test_failed_send_keeps_previous_price_for_retry(self):
        bot.price_state["BTC"] = {"previous": 83100, "direction": None}
        prices = [82900, 2500, 1.1, 116, 90]

        with patch.object(bot, "get_crypto_price", side_effect=prices), patch.object(
            bot, "send_telegram_message", return_value=False
        ):
            bot.check_price_and_alert()

        self.assertEqual(bot.price_state["BTC"]["previous"], 83100)

    def test_partial_delivery_advances_only_past_successful_levels(self):
        bot.price_state["SOL"] = {"previous": 118.42, "direction": None}
        prices = [84000, 2500, 1.1, 116.36, 90]
        sent = []

        with patch.object(bot, "get_crypto_price", side_effect=prices), patch.object(
            bot,
            "send_telegram_message",
            side_effect=lambda message: sent.append(message) or len(sent) == 1,
        ):
            bot.check_price_and_alert()

        self.assertEqual(len(sent), 2)
        self.assertEqual(bot.price_state["SOL"]["previous"], 118)
        self.assertEqual(bot.price_state["SOL"]["direction"], "down")
        self.assertTrue(bot.price_state["SOL"]["previous_is_alert"])

    def test_next_poll_retries_only_the_unsent_level(self):
        bot.price_state["SOL"] = {"previous": 118.42, "direction": None}
        prices = [84000, 2500, 1.1, 116.36, 90] * 2
        sent = []
        send_results = iter([True, False, True])

        with patch.object(bot, "get_crypto_price", side_effect=prices), patch.object(
            bot,
            "send_telegram_message",
            side_effect=lambda message: sent.append(message) or next(send_results),
        ):
            bot.check_price_and_alert()
            bot.check_price_and_alert()

        self.assertIn("$118", sent[0])
        self.assertIn("$117", sent[1])
        self.assertIn("$117", sent[2])
        self.assertNotIn("$118", sent[2])

    def test_bullish_engulfing_strength_uses_previous_highs(self):
        first = {"open": 100, "high": 101, "low": 90, "close": 92}
        second = {"open": 95, "high": 96, "low": 80, "close": 82}
        weak = {"open": 81, "high": 97, "low": 79, "close": 97}
        strong = {"open": 81, "high": 110, "low": 79, "close": 105}
        inside = {"open": 81, "high": 95.5, "low": 79, "close": 95.5}

        self.assertEqual(bot.detect_engulfing(first, second, weak)["strength"], "Weak")
        self.assertEqual(bot.detect_engulfing(first, second, strong)["strength"], "Strong")
        self.assertIsNone(bot.detect_engulfing(first, second, inside))

    def test_bearish_engulfing_mirrors_the_bullish_rule(self):
        first = {"open": 80, "high": 92, "low": 79, "close": 90}
        second = {"open": 88, "high": 100, "low": 87, "close": 98}
        weak = {"open": 99, "high": 101, "low": 86, "close": 86}
        strong = {"open": 99, "high": 101, "low": 70, "close": 75}

        self.assertEqual(bot.detect_engulfing(first, second, weak)["name"], "Bearish Engulfing")
        self.assertEqual(bot.detect_engulfing(first, second, weak)["strength"], "Weak")
        self.assertEqual(bot.detect_engulfing(first, second, strong)["strength"], "Strong")

    def test_engulfing_message_puts_strength_before_the_coin(self):
        pattern = bot.detect_engulfing(
            {"open": 100, "high": 101, "low": 90, "close": 92},
            {"open": 95, "high": 96, "low": 80, "close": 82},
            {"open": 81, "high": 110, "low": 79, "close": 84200},
        )
        message = bot.format_engulfing_message(
            "BTC",
            pattern,
            "4h",
            {"time": 1766073600, "close": 84200},
        )
        self.assertTrue(message.startswith("🟢 (Strong) BTC mô hình nến Bullish Engulfing\n"))
        self.assertIn("Khung: 4h\n", message)
        self.assertIn("💰 Giá đóng: $84,200.00\n", message)
        self.assertNotIn("cây nến", message)

    def test_first_candle_scan_records_without_sending(self):
        candle = {"time": 100, "open": 1, "high": 2, "low": 0.5, "close": 1.5}
        with patch.object(bot, "fetch_closed_candles", return_value={("BTC", "1h"): [candle] * 3}), patch.object(
            bot, "send_telegram_message", return_value=True
        ) as send:
            bot.check_candles_and_alert()
        send.assert_not_called()
        self.assertEqual(bot.candle_state[("BTC", "1h")]["last_time"], 100)

    def test_failed_candle_alert_is_retried_once(self):
        closed = [
            {"time": 1, "open": 100, "high": 101, "low": 90, "close": 92},
            {"time": 2, "open": 95, "high": 96, "low": 80, "close": 82},
            {"time": 3, "open": 81, "high": 110, "low": 79, "close": 105},
        ]
        bot.candle_state[("BTC", "4h")] = {"last_time": 2}
        sent = []
        results = iter([False, True])
        with patch.object(bot, "fetch_closed_candles", return_value={("BTC", "4h"): closed}), patch.object(
            bot,
            "send_telegram_message",
            side_effect=lambda message: sent.append(message) or next(results),
        ):
            bot.check_candles_and_alert()
            self.assertEqual(bot.candle_state[("BTC", "4h")]["last_time"], 2)
            bot.check_candles_and_alert()
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertIn("(Strong)", sent[0])
        self.assertEqual(bot.candle_state[("BTC", "4h")]["last_time"], 3)

    def test_forming_bar_is_dropped_before_pattern_checks(self):
        self.assertEqual(
            bot._parse_tv_bars({"s": [
                {"v": [1, 1, 2, 0.5, 1.5]},
                {"v": [2, 2, 3, 1, 2.5]},
            ]}),
            [{"time": 1, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5}],
        )

    def test_delivery_check_stops_startup_when_chat_cannot_receive_messages(self):
        with patch.object(bot, "send_telegram_message_async", new=AsyncMock(return_value=False)):
            with self.assertRaisesRegex(RuntimeError, "CHAT_ID"):
                asyncio.run(bot.verify_telegram_delivery())


if __name__ == "__main__":
    unittest.main()
