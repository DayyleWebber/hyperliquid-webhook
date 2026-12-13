"""Guards for the load and safety changes around the live bot.

These tests stub `config` the same way the 4-week projection tests do, so they
never touch Hyperliquid, Telegram, or Render.
"""

import asyncio
import os
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

if "config" not in sys.modules:
    _cfg = types.ModuleType("config")
    _cfg.info = MagicMock()
    _cfg.exchange = MagicMock()
    _cfg.MAIN_ADDRESS = "0xabc"
    sys.modules["config"] = _cfg

import bot_state
import grok_supervisor
import hyperliquid_service as hl
import telegram_ui

_ORIGINAL_SEND = telegram_ui.send_telegram
_ORIGINAL_EDIT = telegram_ui.edit_telegram_message
_ORIGINAL_ANSWER = telegram_ui.answer_callback
_ORIGINAL_HANDLE = telegram_ui.handle_telegram_command
_ORIGINAL_CLOSE_ALL = telegram_ui.close_all_positions
_ORIGINAL_CLOSE_WORST = telegram_ui.close_worst_position
_ORIGINAL_PAUSE = telegram_ui.pause_underperforming_coin

DAY_MS = 24 * 60 * 60 * 1000
T0 = 1_733_000_000_000


def _fill(time_ms, closed, fee, oid, side="A"):
    return {
        "coin": "ETH",
        "px": "100",
        "sz": "1",
        "side": side,
        "closedPnl": closed,
        "fee": fee,
        "oid": oid,
        "time": time_ms,
    }


SAMPLE_FILLS = [
    _fill(T0, "0", "1", 1, "B"),
    _fill(T0 + 10 * DAY_MS, "11", "1", 2, "A"),
]


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def json(self):
        return self._payload


class _Client:
    def __init__(self):
        self.payloads = []
        self.is_closed = False

    async def post(self, url, json=None, data=None, files=None, timeout=None):
        self.payloads.append(json if json is not None else data)
        return _Resp({"ok": True})

    async def aclose(self):
        self.is_closed = True


class RuntimeGuardTests(unittest.TestCase):
    def setUp(self):
        hl.clear_account_cache()
        hl.clear_news_cache()
        hl.clear_coin_locks()
        hl.reset_unauthorized_alerts()
        telegram_ui.PENDING_CONFIRMATIONS.clear()
        telegram_ui._grok_busy = False
        telegram_ui._grok_lock = asyncio.Lock()
        telegram_ui._tg_client = None
        telegram_ui._shutting_down = False
        grok_supervisor.clear_repo_cache()

        cfg = hl.config
        cfg.info = MagicMock()
        cfg.exchange = MagicMock()
        cfg.MAIN_ADDRESS = "0xabc"
        cfg.ACTIVE_ALERT_COINS = {}
        cfg.LEVERAGE_SETTINGS = {}
        cfg.BLOCKED_COINS = set()
        cfg.INITIAL_COINS = []
        cfg.BOT_PAUSED = False
        cfg.OVERRIDE_USD_AMOUNT = None
        cfg.USE_TESTNET = True
        cfg.API_EXPIRY_STR = "2027-06-06"
        cfg.UK_TZ = ZoneInfo("Europe/London")
        cfg.MAX_USD_AMOUNT = 250
        cfg.HL_HTTP_TIMEOUT = 10
        cfg.TELEGRAM_BOT_TOKEN = "token"
        cfg.TELEGRAM_CHAT_ID = "5"
        cfg.XAI_API_KEY = ""
        cfg.LAST_UPDATE_ID = 0
        cfg.GROK_CHAT_ACTIVE = False
        cfg.GROK_CHAT_HISTORY = []
        cfg.LAST_PROPOSED_FILE = None
        cfg.LAST_AUDIT_SUMMARY = ""
        cfg.GITHUB_REPO = "DayyleWebber/hyperliquid-webhook"
        cfg.persist_runtime_state = MagicMock()
        cfg.info.user_state.return_value = {
            "marginSummary": {"accountValue": "100", "withdrawable": "80", "totalMarginUsed": "0"},
            "withdrawable": "80",
            "assetPositions": [],
        }
        cfg.info.user_fills.return_value = []
        cfg.info.spot_user_state.return_value = {"balances": []}
        cfg.info.open_orders.return_value = []
        cfg.info.meta.return_value = {
            "universe": [
                {"name": "ETH", "szDecimals": 2},
                {"name": "BTC", "szDecimals": 3},
            ]
        }
        cfg.info.all_mids.return_value = {"ETH": "100", "BTC": "200"}
        cfg.exchange.market_close.return_value = None
        cfg.exchange.market_open.return_value = {
            "status": "ok",
            "response": {"data": {"statuses": [{"filled": {"avgPx": "100", "oid": 1}}]}},
        }
        telegram_ui.config = cfg
        grok_supervisor.config = cfg
        self._sent = []
        self._edited = []

    def tearDown(self):
        telegram_ui.send_telegram = _ORIGINAL_SEND
        telegram_ui.edit_telegram_message = _ORIGINAL_EDIT
        telegram_ui.answer_callback = _ORIGINAL_ANSWER
        telegram_ui.handle_telegram_command = _ORIGINAL_HANDLE
        telegram_ui.close_all_positions = _ORIGINAL_CLOSE_ALL
        telegram_ui.close_worst_position = _ORIGINAL_CLOSE_WORST
        telegram_ui.pause_underperforming_coin = _ORIGINAL_PAUSE
        telegram_ui._tg_client = None
        telegram_ui._shutting_down = False
        telegram_ui._grok_busy = False
        hl.clear_news_cache()
        hl.clear_account_cache()
        hl.clear_coin_locks()
        grok_supervisor.clear_repo_cache()

    def _bind_io(self):
        async def fake_send(message, reply_markup=None):
            self._sent.append((message, reply_markup))

        async def fake_edit(message_id, text, reply_markup=None):
            self._edited.append((message_id, text, reply_markup))

        async def fake_answer(*_args, **_kwargs):
            return None

        telegram_ui.send_telegram = fake_send
        telegram_ui.edit_telegram_message = fake_edit
        telegram_ui.answer_callback = fake_answer

    def test_projections_fetch_fills_once_and_match_direct_math(self):
        hl.config.info.user_fills.return_value = SAMPLE_FILLS
        text = hl.build_scaling_projection()
        direct = hl._format_4week_projection(SAMPLE_FILLS)
        self.assertEqual(hl.config.info.user_fills.call_count, 1)
        self.assertEqual(hl.config.info.user_state.call_count, 0)
        self.assertIn(direct, text)
        self.assertIn("28-day projection: $+25.20", text)

        hl.build_scaling_projection()
        self.assertEqual(hl.config.info.user_fills.call_count, 1)

    def test_status_shares_one_snapshot_and_compact_omits_projections(self):
        hl.config.info.user_fills.return_value = SAMPLE_FILLS
        full = hl.build_status_report()
        self.assertEqual(hl.config.info.user_state.call_count, 1)
        self.assertEqual(hl.config.info.user_fills.call_count, 1)
        self.assertEqual(hl.config.info.spot_user_state.call_count, 1)
        self.assertIn(hl._format_4week_projection(SAMPLE_FILLS), full)
        self.assertIn("28-day projection: $+25.20", full)
        self.assertLess(full.index("📅 4-WEEK PROJECTION"), full.index("🔑 API Key Expiry:"))

        compact = hl.build_compact_status()
        self.assertEqual(hl.config.info.user_state.call_count, 1)
        self.assertEqual(hl.config.info.user_fills.call_count, 1)
        self.assertIn("Account Equity: $100.00", compact)
        self.assertIn("Paused Coins:", compact)
        self.assertIn("Leverage:", compact)
        self.assertNotIn("4-WEEK PROJECTION", compact)
        self.assertNotIn("$333 PER TRADE", compact)

        hl.build_compact_status(force=True)
        self.assertEqual(hl.config.info.user_fills.call_count, 2)
        self.assertEqual(hl.config.info.user_state.call_count, 2)

    def test_health_payload_does_not_call_hyperliquid(self):
        hl.config.BOT_PAUSED = True
        hl.config.BLOCKED_COINS = {"ETH"}
        hl.config.ACTIVE_ALERT_COINS = {"BTC": 1}
        before_state = hl.config.info.user_state.call_count
        before_fills = hl.config.info.user_fills.call_count
        payload = hl.health_payload()
        self.assertEqual(hl.config.info.user_state.call_count, before_state)
        self.assertEqual(hl.config.info.user_fills.call_count, before_fills)
        self.assertNotIn("equity_usd", payload)
        self.assertTrue(payload["paused"])
        self.assertEqual(payload["blocked_coins"], ["ETH"])
        self.assertEqual(payload["known_alert_coins"], ["BTC"])

        account = hl.account_payload()
        self.assertIn("equity_usd", account)
        self.assertEqual(account["equity_usd"], 100.0)
        self.assertGreaterEqual(hl.config.info.user_state.call_count, before_state + 1)

    def test_pause_only_blocks_a_negative_net(self):
        async def scenario():
            hl.config.info.user_fills.return_value = [
                {"coin": "ETH", "closedPnl": "5", "fee": "0.1"},
                {"coin": "BTC", "closedPnl": "1", "fee": "0.1"},
            ]
            text = await hl.pause_underperforming_coin()
            self.assertIn("No underperforming", text)
            self.assertEqual(set(hl.config.BLOCKED_COINS), set())
            hl.config.persist_runtime_state.assert_not_called()

            hl.config.info.user_fills.return_value = [
                {"coin": "ETH", "closedPnl": "2", "fee": "2"},
            ]
            text = await hl.pause_underperforming_coin()
            self.assertIn("not negative", text)
            self.assertEqual(set(hl.config.BLOCKED_COINS), set())

            hl.config.info.user_fills.return_value = [
                {"coin": "ETH", "closedPnl": "1", "fee": "3"},
                {"coin": "BTC", "closedPnl": "4", "fee": "0.1"},
            ]
            hl.config.info.user_state.return_value = {"assetPositions": []}
            text = await hl.pause_underperforming_coin()
            self.assertIn("PAUSED UNDERPERFORMING COIN: ETH", text)
            self.assertEqual(hl.config.BLOCKED_COINS, {"ETH"})
            hl.config.persist_runtime_state.assert_called()

        asyncio.run(scenario())

    def test_pause_uses_open_loss_and_skips_blocked_coins(self):
        async def scenario():
            hl.config.info.user_fills.return_value = []
            hl.config.info.user_state.return_value = {
                "assetPositions": [
                    {"position": {"coin": "ETH", "szi": "1", "unrealizedPnl": "-2.5"}},
                    {"position": {"coin": "BTC", "szi": "1", "unrealizedPnl": "4"}},
                ]
            }
            text = await hl.pause_underperforming_coin()
            self.assertIn("ETH", text)
            self.assertEqual(hl.config.BLOCKED_COINS, {"ETH"})

            hl.config.BLOCKED_COINS = {"ETH"}
            hl.config.persist_runtime_state.reset_mock()
            hl.config.info.user_fills.return_value = [
                {"coin": "ETH", "closedPnl": "-20", "fee": "1"},
                {"coin": "BTC", "closedPnl": "3", "fee": "0.2"},
            ]
            text = await hl.pause_underperforming_coin()
            self.assertIn("No underperforming", text)
            self.assertEqual(hl.config.BLOCKED_COINS, {"ETH"})
            hl.config.persist_runtime_state.assert_not_called()

        asyncio.run(scenario())

    def test_order_errors_are_human_readable_and_block_a_green_tick(self):
        self.assertEqual(
            hl.hl_action_error({"status": "err", "response": "Insufficient margin"}),
            "Insufficient margin",
        )
        nested = {"status": "ok", "response": {"data": {"statuses": [{"error": "Price too far"}]}}}
        self.assertEqual(hl.hl_action_error(nested), "Price too far")
        filled = {"status": "ok", "response": {"data": {"statuses": [{"filled": {"avgPx": "10"}}]}}}
        self.assertIsNone(hl.hl_action_error(filled))

        resting = {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 42}}]}}}
        text = hl.describe_trigger_order(resting, 12.5, "TP (+2.0%)")
        self.assertIn("working (order 42)", text)
        self.assertNotIn("{", text)
        self.assertNotIn("resting", text.lower())

        failed = hl.describe_trigger_order(nested, 9, "SL (-10.0%)")
        self.assertIn("failed (Price too far)", failed)
        self.assertNotIn("{", failed)

        ok, detail = hl.leverage_accepted({"status": "ok", "response": {"type": "default"}})
        self.assertTrue(ok)
        self.assertIn("Applied on Hyperliquid", detail)
        ok, detail = hl.leverage_accepted({"status": "err", "response": "Invalid leverage"})
        self.assertFalse(ok)
        self.assertNotIn("Applied", detail)

    def test_entry_error_does_not_place_protection_or_claim_success(self):
        async def scenario():
            messages = []

            async def notify(message, reply_markup=None):
                messages.append(message)

            hl.config.exchange.market_open.return_value = {
                "status": "ok",
                "response": {"data": {"statuses": [{"error": "Insufficient margin"}]}},
            }
            await hl.execute_trade_task(
                {"coin": "ETH", "position": "long", "usd_amount": 20, "tp_percent": 2, "sl_percent": 10},
                notify,
            )
            self.assertTrue(messages)
            self.assertIn("entry failed", messages[-1])
            self.assertIn("Insufficient margin", messages[-1])
            self.assertFalse(any(item.startswith("✅") for item in messages))
            hl.config.exchange.order.assert_not_called()

        asyncio.run(scenario())

    def test_protection_failure_is_reported_without_the_raw_object(self):
        async def scenario():
            messages = []

            async def notify(message, reply_markup=None):
                messages.append(message)

            hl.config.exchange.market_open.return_value = {
                "status": "ok",
                "response": {"data": {"statuses": [{"filled": {"avgPx": "101", "oid": 7}}]}},
            }
            hl.config.exchange.order.side_effect = [
                {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 11}}]}}},
                {"status": "ok", "response": {"data": {"statuses": [{"error": "SL rejected"}]}}},
            ]
            await hl.execute_trade_task(
                {"coin": "ETH", "position": "long", "usd_amount": 20, "tp_percent": 2, "sl_percent": 10},
                notify,
            )
            body = messages[-1]
            self.assertTrue(body.startswith("⚠️"))
            self.assertIn("working (order 11)", body)
            self.assertIn("SL (-10.0%) $", body)
            self.assertIn("failed (SL rejected)", body)
            self.assertNotIn("{", body)
            self.assertNotIn("statuses", body)

        asyncio.run(scenario())

    def test_same_coin_alerts_do_not_overlap_and_different_coins_can(self):
        async def run_pair(coins):
            state = {"current": 0, "max": 0}

            def slow_mids():
                state["current"] += 1
                state["max"] = max(state["max"], state["current"])
                time.sleep(0.2)
                state["current"] -= 1
                return {"ETH": "100", "BTC": "200"}

            hl.config.info.all_mids.side_effect = slow_mids

            async def notify(_message, reply_markup=None):
                return None

            await asyncio.gather(*[
                hl.execute_trade_task(
                    {"coin": coin, "position": "long", "usd_amount": 20, "tp_percent": 0, "sl_percent": 0},
                    notify,
                )
                for coin in coins
            ])
            return state["max"]

        self.assertEqual(asyncio.run(run_pair(["ETH", "ETH"])), 1)
        hl.clear_coin_locks()
        self.assertEqual(asyncio.run(run_pair(["ETH", "BTC"])), 2)

    def test_apply_leverage_saves_only_when_hyperliquid_accepts(self):
        async def scenario():
            hl.config.exchange.update_leverage.return_value = {"status": "err", "response": "Invalid leverage"}
            ok, text = await hl.apply_leverage("ETH", 20)
            self.assertFalse(ok)
            self.assertNotIn("ETH", hl.config.LEVERAGE_SETTINGS)
            self.assertIn("not changed", text)
            self.assertNotIn("Applied on Hyperliquid", text)
            hl.config.persist_runtime_state.assert_not_called()

            hl.config.exchange.update_leverage.return_value = {"status": "ok", "response": {"type": "default"}}
            ok, text = await hl.apply_leverage("ETH", 5)
            self.assertTrue(ok)
            self.assertEqual(hl.config.LEVERAGE_SETTINGS["ETH"], 5)
            self.assertIn("Applied on Hyperliquid", text)
            hl.config.persist_runtime_state.assert_called()

        asyncio.run(scenario())

    def test_size_cap_and_confirmation_flow(self):
        self.assertEqual(telegram_ui.parse_size_argument("500", 250), ("above_max", 500.0))
        self.assertEqual(telegram_ui.parse_size_argument("20", 250), ("ok", 20.0))
        self.assertEqual(telegram_ui.parse_size_argument("default", 250)[0], "reset")
        self.assertEqual(telegram_ui.parse_size_argument("9", 250)[0], "below_min")
        self.assertEqual(telegram_ui.parse_size_argument("nope", 250)[0], "invalid")

        kb = telegram_ui.stage_confirmation("close_all", now=1_000)
        token = kb["inline_keyboard"][0][0]["callback_data"][4:]
        self.assertEqual(telegram_ui.consume_confirmation(token, now=1_059), ("ok", "close_all"))
        self.assertEqual(telegram_ui.consume_confirmation(token, now=1_059)[0], "missing")
        kb = telegram_ui.stage_confirmation("close_worst", now=1_000)
        token = kb["inline_keyboard"][0][0]["callback_data"][4:]
        self.assertEqual(telegram_ui.consume_confirmation(token, now=1_060), ("expired", None))
        telegram_ui.stage_confirmation("close_all", now=2_000)
        self.assertEqual(len(telegram_ui.PENDING_CONFIRMATIONS), 1)
        kb = telegram_ui.stage_confirmation("close_all", now=2_001)
        self.assertEqual(len(telegram_ui.PENDING_CONFIRMATIONS), 1)
        telegram_ui.cancel_confirmation(kb["inline_keyboard"][0][0]["callback_data"][4:])
        self.assertEqual(telegram_ui.PENDING_CONFIRMATIONS, {})

    def test_destructive_buttons_wait_for_confirm(self):
        async def scenario():
            self._bind_io()
            called = []

            async def fake_close():
                called.append("close")
                return "🚨 Emergency Close-All executed!\nClosed: ETH"

            async def fake_worst():
                called.append("worst")
                return "closed worst"

            async def fake_pause():
                called.append("pause")
                return "paused ETH"

            telegram_ui.close_all_positions = fake_close
            telegram_ui.close_worst_position = fake_worst
            telegram_ui.pause_underperforming_coin = fake_pause

            await telegram_ui.handle_telegram_command("🚨 Close All")
            await telegram_ui.handle_telegram_command("/closeall")
            await telegram_ui.handle_inline_callback({
                "id": "1", "data": "status_close_worst", "message": {"message_id": 2},
            })
            await telegram_ui.handle_inline_callback({
                "id": "2", "data": "audit_pause_worst", "message": {"message_id": 3},
            })
            self.assertEqual(called, [])
            self.assertTrue(any("CLOSE ALL" in msg for msg, _kb in self._sent))

            markup = self._sent[-1][1]
            # The last prompt is pause; confirm an earlier close-all instead.
            close_markup = next(kb for msg, kb in self._sent if "CLOSE ALL" in msg)
            await telegram_ui.handle_inline_callback({
                "id": "3",
                "data": close_markup["inline_keyboard"][0][1]["callback_data"],
                "message": {"message_id": 8},
            })
            self.assertEqual(called, [])
            self.assertTrue(any("Cancelled" in text for _mid, text, _kb in self._edited))

            await telegram_ui.handle_telegram_command("/closeall")
            close_markup = next(kb for msg, kb in reversed(self._sent) if msg.startswith("⚠️ CLOSE ALL"))
            await telegram_ui.handle_inline_callback({
                "id": "4",
                "data": close_markup["inline_keyboard"][0][0]["callback_data"],
                "message": {"message_id": 9},
            })
            self.assertEqual(called, ["close"])
            self.assertTrue(any("Close-All" in text for _mid, text, _kb in self._edited))

            # Expire a fresh close-worst prompt.
            await telegram_ui.handle_inline_callback({
                "id": "5", "data": "status_close_worst", "message": {"message_id": 10},
            })
            worst_markup = next(kb for msg, kb in reversed(self._sent) if "CLOSE WORST" in msg)
            token = worst_markup["inline_keyboard"][0][0]["callback_data"][4:]
            telegram_ui.PENDING_CONFIRMATIONS[token]["expires"] = time.time() - 5
            await telegram_ui.handle_inline_callback({
                "id": "6",
                "data": worst_markup["inline_keyboard"][0][0]["callback_data"],
                "message": {"message_id": 11},
            })
            self.assertEqual(called, ["close"])
            self.assertTrue(any("expired" in text for _mid, text, _kb in self._edited))

        asyncio.run(scenario())

    def test_status_is_compact_and_refreshes_edit_in_place(self):
        async def scenario():
            self._bind_io()
            hl.config.info.user_fills.return_value = SAMPLE_FILLS
            await telegram_ui.handle_telegram_command("/status")
            text, markup = self._sent[-1]
            self.assertIn("Account Equity: $100.00", text)
            self.assertNotIn("4-WEEK PROJECTION", text)
            self.assertIn("show_projections", str(markup))

            await telegram_ui.handle_telegram_command("/projections")
            proj, proj_kb = self._sent[-1]
            self.assertIn("28-day projection: $+25.20", proj)
            self.assertIn("projections_refresh", str(proj_kb))

            await telegram_ui.handle_telegram_command("/history")
            hist, hist_kb = self._sent[-1]
            self.assertIn("CLOSED TRADES", hist)
            self.assertIn("ETH", hist)
            self.assertEqual(hist_kb["inline_keyboard"][0][0]["callback_data"], "history_refresh")

            await telegram_ui.handle_inline_callback({
                "id": "h", "data": "history_refresh", "message": {"message_id": 15},
            })
            self.assertEqual(self._edited[-1][0], 15)
            self.assertIn("CLOSED TRADES", self._edited[-1][1])

            await telegram_ui.handle_telegram_command("/report")
            report, report_kb = self._sent[-1]
            self.assertIn("ACCOUNT SUMMARY", report)
            self.assertNotIn("4-WEEK PROJECTION", report)
            self.assertIn("report_refresh", str(report_kb))

            await telegram_ui.handle_inline_callback({
                "id": "r", "data": "report_refresh", "message": {"message_id": 16},
            })
            self.assertEqual(self._edited[-1][0], 16)
            self.assertIn("ACCOUNT SUMMARY", self._edited[-1][1])
            self.assertNotIn("4-WEEK PROJECTION", self._edited[-1][1])

        asyncio.run(scenario())

    def test_trade_notification_does_not_attach_the_reply_keyboard(self):
        async def scenario():
            client = _Client()
            telegram_ui._tg_client = client
            await telegram_ui.send_telegram("✅ LONG ETH")
            self.assertNotIn("reply_markup", client.payloads[0])
            await telegram_ui.send_telegram("menu", reply_markup=telegram_ui.MAIN_MENU)
            self.assertIn("keyboard", client.payloads[1]["reply_markup"])
            labels = [
                button["text"]
                for row in client.payloads[1]["reply_markup"]["keyboard"]
                for button in row
            ]
            self.assertIn("📅 Projections", labels)
            self.assertIn("🚨 Close All", labels)
            self.assertIn("📊 Status", labels)

        asyncio.run(scenario())

    def test_size_command_refuses_the_cap(self):
        async def scenario():
            self._bind_io()
            await telegram_ui.handle_telegram_command("/size 500")
            self.assertIsNone(hl.config.OVERRIDE_USD_AMOUNT)
            self.assertIn("$250.00", self._sent[-1][0])
            self.assertIn("MAX_USD_AMOUNT", self._sent[-1][0])
            hl.config.persist_runtime_state.assert_not_called()
            await telegram_ui.handle_telegram_command("/size 20")
            self.assertEqual(hl.config.OVERRIDE_USD_AMOUNT, 20.0)
            hl.config.persist_runtime_state.assert_called()

        asyncio.run(scenario())

    def test_runtime_state_file_and_env_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nested", "bot_state.json")
            bot_state.save_runtime_state(path, True, 25.5, {"eth", "BTC"}, {"Link": "5"})
            loaded = bot_state.load_runtime_state(path)
            ns = types.SimpleNamespace(
                BOT_PAUSED=False,
                OVERRIDE_USD_AMOUNT=None,
                BLOCKED_COINS=set(),
                LEVERAGE_SETTINGS={"OLD": 1},
            )
            bot_state.apply_payload(ns, loaded)
            self.assertTrue(ns.BOT_PAUSED)
            self.assertEqual(ns.OVERRIDE_USD_AMOUNT, 25.5)
            self.assertEqual(ns.BLOCKED_COINS, {"ETH", "BTC"})
            self.assertEqual(ns.LEVERAGE_SETTINGS, {"LINK": 5})
            self.assertIsNone(bot_state.load_runtime_state(os.path.join(tmp, "missing.json")))

        env = {
            "BOT_PAUSED": "true",
            "BLOCKED_COINS": "eth, bnb",
            "LEVERAGE_SETTINGS": "SOL:3,LINK:10",
            "OVERRIDE_USD_AMOUNT": "40",
        }
        payload = bot_state.seed_from_env(env)
        self.assertTrue(payload["bot_paused"])
        self.assertEqual(payload["blocked_coins"], ["ETH", "BNB"])
        self.assertEqual(payload["leverage_settings"], {"SOL": 3, "LINK": 10})
        self.assertEqual(payload["override_usd_amount"], 40.0)
        self.assertTrue(bot_state.env_has_runtime_seed(env))
        self.assertFalse(bot_state.env_has_runtime_seed({}))
        self.assertEqual(
            bot_state.runtime_state_path({"BOT_STATE_PATH": "/data/x.json"}, lambda _path: False),
            "/data/x.json",
        )
        self.assertEqual(
            bot_state.runtime_state_path({}, lambda path: path == "/var/data"),
            "/var/data/bot_state.json",
        )
        fallback = bot_state.runtime_state_path({}, lambda _path: False)
        self.assertTrue(fallback.endswith(os.path.join("hyperliquid-webhook", "bot_state.json")) or fallback.endswith("bot_state.json"))

    def test_unauthorized_webhook_alerts_are_aggregated(self):
        first = hl.next_unauthorized_webhook_alert(1_000)
        self.assertIn("unauthorized webhook", first.lower())
        self.assertNotIn("suppressed", first)
        self.assertIsNone(hl.next_unauthorized_webhook_alert(1_010))
        self.assertIsNone(hl.next_unauthorized_webhook_alert(1_020))
        later = hl.next_unauthorized_webhook_alert(1_000 + hl.UNAUTH_ALERT_INTERVAL)
        self.assertIn("2 more", later)

    def test_poll_errors_back_off_and_one_bad_update_does_not_stop_the_batch(self):
        self.assertEqual(telegram_ui.interpret_poll(409, {})[0], "conflict")
        self.assertEqual(
            telegram_ui.interpret_poll(200, {"ok": False, "error_code": 409, "description": "Conflict"})[0],
            "conflict",
        )
        self.assertEqual(
            telegram_ui.interpret_poll(200, {"ok": False, "error_code": 401, "description": "Unauthorized"})[0],
            "error",
        )
        kind, updates = telegram_ui.interpret_poll(200, {"ok": True, "result": [{"update_id": 3}]})
        self.assertEqual(kind, "ok")
        self.assertEqual(updates[0]["update_id"], 3)
        self.assertEqual(telegram_ui.interpret_poll(200, None)[0], "error")
        self.assertEqual(telegram_ui.next_poll_backoff(2, "conflict"), 4)
        self.assertEqual(telegram_ui.next_poll_backoff(40, "error"), 60)
        self.assertEqual(telegram_ui.next_poll_backoff(40, "ok"), 2)

        async def scenario():
            seen = []

            async def fake_cmd(text):
                seen.append(text)
                if text == "boom":
                    raise RuntimeError("nope")

            telegram_ui.handle_telegram_command = fake_cmd
            await telegram_ui.handle_update_batch([
                {"update_id": 1, "message": {"chat": {"id": "5"}, "text": "boom"}},
                {"update_id": 2, "message": {"chat": {"id": "5"}, "text": "/status"}},
            ])
            self.assertEqual(seen, ["boom", "/status"])
            self.assertEqual(hl.config.LAST_UPDATE_ID, 2)

        asyncio.run(scenario())

    def test_startup_drops_pending_updates_without_running_them(self):
        class FakeClient:
            def __init__(self):
                self.calls = []

            async def get(self, url, params=None, timeout=None):
                self.calls.append(params)
                if params.get("offset") == -1:
                    return _Resp({"ok": True, "result": [{"update_id": 50, "message": {"text": "/closeall"}}]})
                return _Resp({"ok": True, "result": []})

        async def scenario():
            client = FakeClient()
            hl.config.LAST_UPDATE_ID = 0
            dropped = await telegram_ui.discard_pending_updates(client)
            self.assertEqual(dropped, 50)
            self.assertEqual(hl.config.LAST_UPDATE_ID, 50)
            self.assertEqual(client.calls[1]["offset"], 51)

        asyncio.run(scenario())

    def test_news_feeds_run_concurrently_and_the_digest_is_cached(self):
        async def scenario():
            state = {"current": 0, "max": 0, "calls": 0}
            original = hl._fetch_feed

            async def fake_fetch(_client, source, _url):
                state["calls"] += 1
                state["current"] += 1
                state["max"] = max(state["max"], state["current"])
                await asyncio.sleep(0.05)
                state["current"] -= 1
                xml = "<rss><channel><item><title>Bitcoin ETF update</title></item></channel></rss>"
                return source, xml

            hl._fetch_feed = fake_fetch
            try:
                hl.clear_news_cache()
                first = await hl.build_news_report()
                second = await hl.build_news_report()
            finally:
                hl._fetch_feed = original
                hl.clear_news_cache()
            self.assertEqual(state["max"], 3)
            self.assertEqual(state["calls"], 3)
            self.assertEqual(first, second)
            self.assertIn("Bitcoin ETF update", first)

        asyncio.run(scenario())

    def test_grok_repo_snapshot_is_cached_and_jobs_are_single_flight(self):
        async def scenario():
            calls = {"n": 0}
            original = grok_supervisor.get_local_repo_snapshot

            def fake_snapshot():
                calls["n"] += 1
                return "--- main.py (1 lines) ---\nprint(1)\n"

            grok_supervisor.get_local_repo_snapshot = fake_snapshot
            try:
                grok_supervisor.clear_repo_cache()
                first = await grok_supervisor.fetch_github_repo_files()
                second = await grok_supervisor.fetch_github_repo_files()
            finally:
                grok_supervisor.get_local_repo_snapshot = original
                grok_supervisor.clear_repo_cache()
            self.assertEqual(first, second)
            self.assertEqual(calls["n"], 1)
            self.assertIn("main.py", first)

            self._bind_io()
            started = asyncio.Event()
            release = asyncio.Event()

            async def job():
                started.set()
                await release.wait()

            started_ok = await telegram_ui.schedule_grok("⏳ Working on the first one", job)
            self.assertTrue(started_ok)
            await asyncio.wait_for(started.wait(), 1)
            self.assertTrue(any("Working on the first one" in msg for msg, _kb in self._sent))
            again = await telegram_ui.schedule_grok("second", job)
            self.assertFalse(again)
            self.assertTrue(any("already working" in msg for msg, _kb in self._sent))
            release.set()
            for _ in range(20):
                if not telegram_ui.grok_is_busy():
                    break
                await asyncio.sleep(0.01)
            self.assertFalse(telegram_ui.grok_is_busy())

        asyncio.run(scenario())
