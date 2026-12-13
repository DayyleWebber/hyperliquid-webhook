"""Unit tests for the 28-day projection in hyperliquid_service.

Hyperliquid userFills records use `time` as unix milliseconds and return one
object per fill. Partial fills share an `oid`. `fee` is charged on entry legs
(closedPnl == 0) as well as exits, and already includes builderFee.
"""

import sys
import types
import unittest
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

_config = types.ModuleType("config")
_config.info = MagicMock()
_config.MAIN_ADDRESS = "0xabc"
sys.modules["config"] = _config

import hyperliquid_service as hl  # noqa: E402

DAY_MS = 24 * 60 * 60 * 1000
T0 = 1_733_000_000_000


def fill(
    *,
    time_ms=None,
    closed_pnl="0",
    fee="0",
    oid=1,
    coin="ETH",
    side="A",
    builder_fee=None,
):
    row = {
        "coin": coin,
        "px": "100",
        "sz": "1",
        "side": side,
        "closedPnl": closed_pnl,
        "fee": fee,
        "oid": oid,
        "tid": int(oid) * 1000 + (0 if time_ms is None else int(time_ms) % 997),
        "dir": "Open Long" if float(closed_pnl) == 0 else "Close Long",
    }
    if time_ms is not None:
        row["time"] = time_ms
    if builder_fee is not None:
        row["builderFee"] = builder_fee
    return row


class FourWeekProjectionTests(unittest.TestCase):
    def setUp(self):
        hl.clear_account_cache()
        hl.config.info.user_fills.side_effect = None
        hl.config.info.user_fills.return_value = []

    def _project(self, fills):
        hl.config.info.user_fills.return_value = fills
        text = hl.build_4week_projection()
        hl.config.info.user_fills.assert_called_with(hl.config.MAIN_ADDRESS)
        return text

    def test_empty_fills_and_entries_only(self):
        empty = "📅 4-WEEK PROJECTION\nNo closed trades to project yet."
        self.assertEqual(self._project([]), empty)
        self.assertEqual(self._project(None), empty)
        entries = [
            fill(time_ms=T0, closed_pnl="0", fee="0.40", oid=1),
            fill(time_ms=T0 + 3 * 60 * 60 * 1000, closed_pnl="0.0", fee="0.25", oid=2),
        ]
        self.assertEqual(self._project(entries), empty)

    def test_sub_day_history_uses_one_day_floor(self):
        # 3 hours of history. Without the floor this would annualize as if
        # the whole rate happened in 0.125 day (28 / 0.125 = 224x the net).
        fills = [
            fill(time_ms=T0, closed_pnl="0", fee="0.60", oid=1, side="B"),
            fill(time_ms=T0 + 3 * 60 * 60 * 1000, closed_pnl="5", fee="0.40", oid=2),
        ]
        text = self._project(fills)
        self.assertIn("Based on 1 closing fill over 1 day of data (1-day floor):", text)
        self.assertIn("Daily Avg PnL: $+4.00", text)
        self.assertIn("28-day projection: $+112.00", text)
        self.assertNotIn("$+896.00", text)
        self.assertNotIn("0 day", text)

    def test_exactly_one_day_does_not_apply_floor(self):
        fills = [
            fill(time_ms=T0, closed_pnl="0", fee="0.5", oid=1, side="B"),
            fill(time_ms=T0 + DAY_MS, closed_pnl="4.5", fee="0.5", oid=2),
        ]
        text = self._project(fills)
        self.assertIn("Based on 1 closing fill over 1 day of data:", text)
        self.assertNotIn("1-day floor", text)
        self.assertIn("Daily Avg PnL: $+3.50", text)
        self.assertIn("28-day projection: $+98.00", text)

    def test_span_above_one_day_is_not_floored(self):
        fills = [
            fill(time_ms=T0, closed_pnl="0", fee="0.50", oid=1, side="B"),
            fill(time_ms=T0 + int(1.5 * DAY_MS), closed_pnl="4", fee="0.50", oid=2),
        ]
        text = self._project(fills)
        self.assertIn("over 1.5 days of data:", text)
        self.assertNotIn("1-day floor", text)
        self.assertIn("Daily Avg PnL: $+2.00", text)
        self.assertIn("28-day projection: $+56.00", text)

    def test_multi_day_history_scales_by_elapsed_days(self):
        # 5-day losing window and a 14-day winning window. The old code
        # divided by 1 day, so these would print 28x the net instead of
        # net / days * 28.
        five_day = [
            fill(time_ms=T0, closed_pnl="0", fee="1", oid=11, side="B"),
            fill(time_ms=T0 + 5 * DAY_MS, closed_pnl="-8", fee="1", oid=12),
        ]
        text = self._project(five_day)
        self.assertIn("over 5 days of data:", text)
        self.assertNotIn("1-day floor", text)
        self.assertIn("Daily Avg PnL: $-2.00", text)
        self.assertIn("28-day projection: $-56.00", text)
        self.assertNotIn("$-280.00", text)

        fourteen_day = [
            fill(time_ms=T0, closed_pnl="0", fee="1.25", oid=21, side="B"),
            fill(time_ms=T0 + 14 * DAY_MS, closed_pnl="16.25", fee="1", oid=22),
        ]
        text = self._project(fourteen_day)
        self.assertIn("Based on 1 closing fill over 14 days of data:", text)
        self.assertIn("Daily Avg PnL: $+1.00", text)
        self.assertIn("28-day projection: $+28.00", text)
        self.assertNotIn("$+392.00", text)

    def test_entry_and_exit_fees_are_both_subtracted(self):
        # 10-day span, two distinct closing orders. Entry fee is $1 on a
        # closedPnl == 0 fill; each exit fee is $1. Net = 23 - 3 = 20.
        fills = [
            fill(time_ms=T0, closed_pnl="0", fee="1", oid=1, side="B"),
            fill(time_ms=T0 + 10 * DAY_MS, closed_pnl="15", fee="1", oid=2),
            fill(time_ms=T0 + 10 * DAY_MS, closed_pnl="8", fee="1", oid=3),
        ]
        text = self._project(fills)
        self.assertIn("Based on 2 closing fills over 10 days of data:", text)
        self.assertNotIn("across", text)
        self.assertNotIn("trades", text)
        self.assertIn("Daily Avg PnL: $+2.00", text)
        self.assertIn("28-day projection: $+56.00", text)
        # Exit fees only would leave net 21 and a $+58.80 projection.
        self.assertNotIn("$+58.80", text)
        self.assertIn("⚠️ Extrapolation only.", text)

    def test_partial_fills_are_not_counted_as_separate_trades(self):
        # Two partial closes of order 9, plus the entry fee on order 8.
        # Net = 6 - 0.25 - 0.25 - 0.50 = 5 over 7 days -> 28-day = $20.
        fills = [
            fill(time_ms=T0, closed_pnl="0", fee="0.50", oid=8, side="B"),
            fill(time_ms=T0 + 7 * DAY_MS, closed_pnl="3", fee="0.25", oid=9),
            fill(time_ms=T0 + 7 * DAY_MS + 5, closed_pnl="3", fee="0.25", oid=9),
        ]
        text = self._project(fills)
        self.assertIn(
            "Based on 2 closing fills across 1 order over 7 days of data:",
            text,
        )
        self.assertNotIn("2 trades", text)
        self.assertIn("Daily Avg PnL: $+0.71", text)
        self.assertIn("28-day projection: $+20.00", text)

    def test_negative_fee_rebate_increases_net(self):
        fills = [
            fill(time_ms=T0, closed_pnl="0", fee="0.2", oid=1, side="B"),
            fill(time_ms=T0 + 2 * DAY_MS, closed_pnl="10", fee="-0.5", oid=2),
        ]
        text = self._project(fills)
        self.assertIn("Daily Avg PnL: $+5.15", text)
        self.assertIn("28-day projection: $+144.20", text)

    def test_builder_fee_is_not_subtracted_twice(self):
        # Docs: `fee` is the total fee, inclusive of builderFee.
        fills = [
            fill(time_ms=T0, closed_pnl="0", fee="0", oid=1, side="B"),
            fill(
                time_ms=T0 + 4 * DAY_MS,
                closed_pnl="10",
                fee="1.0",
                oid=2,
                builder_fee="0.4",
            ),
        ]
        text = self._project(fills)
        self.assertIn("Daily Avg PnL: $+2.25", text)
        self.assertIn("28-day projection: $+63.00", text)
        self.assertNotIn("$+60.20", text)

    def test_missing_timestamps_fall_back_to_one_day_floor(self):
        fills = [
            {"coin": "BTC", "side": "B", "closedPnl": "0", "fee": "0.5", "oid": 1},
            {"coin": "BTC", "side": "A", "closedPnl": "4", "oid": 2, "px": "100", "sz": "1"},
        ]
        text = self._project(fills)
        self.assertIn("1 day of data (1-day floor)", text)
        self.assertIn("Daily Avg PnL: $+3.50", text)
        self.assertIn("28-day projection: $+98.00", text)

    def test_fetch_error_is_reported(self):
        hl.config.info.user_fills.side_effect = TimeoutError("timeout")
        text = hl.build_4week_projection()
        self.assertEqual(text, "📅 4-WEEK PROJECTION\nError: timeout")

    def test_scaling_and_status_reports_include_projection(self):
        fills = [
            fill(time_ms=T0, closed_pnl="0", fee="1", oid=1, side="B"),
            fill(time_ms=T0 + 10 * DAY_MS, closed_pnl="11", fee="1", oid=2),
        ]
        hl.config.info.user_fills.return_value = fills

        scaling = hl.build_scaling_projection()
        self.assertIn("📈 ACTUAL P&L (Real Trades - Current Wallet)", scaling)
        self.assertIn("📊 $333 PER TRADE PROJECTION", scaling)
        self.assertIn("💡 $1000 ALLOCATION RECOMMENDATION", scaling)
        self.assertIn("📅 4-WEEK PROJECTION", scaling)
        self.assertIn("Based on 1 closing fill over 10 days of data:", scaling)
        self.assertIn("28-day projection: $+25.20", scaling)
        self.assertLess(
            scaling.index("💡 $1000 ALLOCATION RECOMMENDATION"),
            scaling.index("📅 4-WEEK PROJECTION"),
        )

        hl.config.info.user_state.return_value = {
            "marginSummary": {
                "accountValue": "100",
                "withdrawable": "80",
                "totalMarginUsed": "0",
            },
            "withdrawable": "80",
            "assetPositions": [],
        }
        hl.config.info.spot_user_state.return_value = {"balances": []}
        hl.config.ACTIVE_ALERT_COINS = {}
        hl.config.LEVERAGE_SETTINGS = {}
        hl.config.BLOCKED_COINS = set()
        hl.config.INITIAL_COINS = []
        hl.config.API_EXPIRY_STR = "2027-06-06"
        hl.config.UK_TZ = ZoneInfo("Europe/London")
        hl.config.BOT_PAUSED = False
        hl.config.USE_TESTNET = True
        hl.config.OVERRIDE_USD_AMOUNT = None

        status = hl.build_status_report()
        self.assertIn("📊 BOT STATUS REPORT", status)
        self.assertIn("Account Equity: $100.00", status)
        self.assertIn("📅 4-WEEK PROJECTION", status)
        self.assertIn("28-day projection: $+25.20", status)
        self.assertIn("🔑 API Key Expiry:", status)
        self.assertLess(status.index("📅 4-WEEK PROJECTION"), status.index("🔑 API Key Expiry:"))


if __name__ == "__main__":
    unittest.main()
