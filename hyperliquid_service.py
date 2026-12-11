import time
import xml.etree.ElementTree as ET
from datetime import datetime, date, timedelta
import httpx
import config

NEWS_FEEDS = [
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
]

WATCH_KEYWORDS = (
    "link", "chainlink", "bnb", "binance", "zec", "zcash",
    "bitcoin", "btc", "eth", "ethereum", "solana", "sol",
    "fed", "sec", "etf", "cpi", "hack", "exploit"
)


def get_live_alert_coins() -> list[str]:
    """Discovers active tickers dynamically from live webhooks, open positions, recent fills, overrides, and optional ALERT_COINS."""
    discovered: list[str] = []

    def add_coin(c: str | None):
        if not c:
            return
        sym = str(c).strip().upper()
        if sym and sym not in discovered:
            discovered.append(sym)

    # 1. Tickers that have fired live webhooks during this runtime (most recent first)
    for coin, _ts in sorted(config.ACTIVE_ALERT_COINS.items(), key=lambda x: x[1], reverse=True):
        add_coin(coin)

    # 2. Tickers with active leverage overrides or paused states
    for coin in sorted(config.LEVERAGE_SETTINGS.keys()):
        add_coin(coin)
    for coin in sorted(config.BLOCKED_COINS):
        add_coin(coin)

    # 3. Tickers with currently open Hyperliquid positions
    try:
        state = config.info.user_state(config.MAIN_ADDRESS)
        for item in state.get("assetPositions", []):
            pos = item.get("position", {})
            if float(pos.get("szi", 0)) != 0:
                add_coin(pos.get("coin"))
    except Exception as e:
        print("Live position coin discovery error:", repr(e))

    # 4. Tickers seen in recent Hyperliquid fills (survives server restarts automatically)
    try:
        for f in config.info.user_fills(config.MAIN_ADDRESS)[:40]:
            add_coin(f.get("coin"))
    except Exception as e:
        print("Recent fills coin discovery error:", repr(e))

    # 5. Optional seed list via ALERT_COINS env var if set
    for coin in config.INITIAL_COINS:
        add_coin(coin)

    return discovered


def get_coin_decimals(coin: str) -> int:
    for asset in config.info.meta()["universe"]:
        if asset["name"] == coin:
            return asset["szDecimals"]
    return 1


def round_hl_price(price: float, sz_decimals: int) -> float:
    return round(float(f"{price:.5g}"), max(0, 6 - sz_decimals))


def cancel_open_orders_for_coin(coin: str):
    try:
        for order in config.info.open_orders(config.MAIN_ADDRESS):
            if order.get("coin") == coin:
                config.exchange.cancel(coin, order["oid"])
    except Exception as e:
        print(f"Cancel error {coin}:", repr(e))


def get_days_until_expiry() -> int:
    try:
        return (date.fromisoformat(config.API_EXPIRY_STR) - datetime.now(config.UK_TZ).date()).days
    except Exception:
        return -1


def format_leverage_summary() -> str:
    if not config.LEVERAGE_SETTINGS:
        return "Exchange Default (No overrides)"
    return ", ".join(f"{c}: {lev}x" for c, lev in sorted(config.LEVERAGE_SETTINGS.items()))


def get_account_balances(state: dict) -> tuple[float, float]:
    """
    Returns (account_equity, available_margin) across both standard Perps Clearinghouse
    and Unified Account / Spot USDC collateral.
    """
    margin_summary = state.get("marginSummary", {})
    perps_equity = float(margin_summary.get("accountValue", 0))
    # Note: 'withdrawable' is a top-level field on user_state, not inside marginSummary
    perps_withdrawable = float(state.get("withdrawable", margin_summary.get("withdrawable", 0)))
    total_margin_used = float(margin_summary.get("totalMarginUsed", 0))

    spot_usdc_total = 0.0
    spot_usdc_available = 0.0
    try:
        spot_state = config.info.spot_user_state(config.MAIN_ADDRESS)
        for bal in spot_state.get("balances", []):
            if str(bal.get("coin", "")).upper() == "USDC":
                total = float(bal.get("total", 0))
                hold = float(bal.get("hold", 0))
                spot_usdc_total = total
                spot_usdc_available = max(0.0, total - hold)
                break
    except Exception as e:
        print("Spot user state check error:", repr(e))

    # In Unified Account mode, USDC lives in Spot Clearinghouse and collateralises perps
    if perps_equity == 0 and spot_usdc_total > 0:
        unrealized_pnl = sum(
            float(item.get("position", {}).get("unrealizedPnl", 0))
            for item in state.get("assetPositions", [])
        )
        equity = spot_usdc_total + unrealized_pnl
        available = max(0.0, spot_usdc_available - total_margin_used)
    else:
        equity = perps_equity + spot_usdc_total
        available = perps_withdrawable + spot_usdc_available

    return equity, available


def build_scaling_projection() -> str:
    """Projects performance using $333.33 per signal on a $1000 account (3 signals)."""
    fills = config.info.user_fills(config.MAIN_ADDRESS)
    if not fills:
        return "📈 SCALING PROJECTIONS\nInsufficient history for projections."

    cutoff = datetime.now().timestamp() * 1000 - (90 * 86400 * 1000)
    recent = [f for f in fills if float(f.get("time", 0)) >= cutoff and float(f.get("closedPnl", 0)) != 0]
    if len(recent) < 5:
        recent = [f for f in fills if float(f.get("closedPnl", 0)) != 0][:30]

    if not recent:
        return "📈 SCALING PROJECTIONS\nNo closed trades in last 3 months."

    coin_pnl = {}
    total_net, wins = 0.0, 0
    for f in recent:
        c = f.get("coin")
        net = float(f.get("closedPnl", 0)) - float(f.get("fee", 0))
        total_net += net
        wins += 1 if net > 0 else 0
        coin_pnl[c] = coin_pnl.get(c, 0.0) + net

    n = len(recent)
    win_rate = wins / n

    # Scale to $333.33 per signal
    scale_factor = 333.33 / 50
    scaled_avg_net = (total_net / n) * scale_factor
    avg_pct = (scaled_avg_net / 333.33) * 100 if scaled_avg_net else 0

    days = max(30, (datetime.now().timestamp() * 1000 - recent[-1]["time"]) / (86400 * 1000))
    daily_trades = n / days
    monthly_trades = daily_trades * 30

    proj_30d = 1000 * ((1 + avg_pct / 100) ** monthly_trades) if avg_pct > 0 else 1000
    proj_90d = 1000 * ((1 + avg_pct / 100) ** (monthly_trades * 3)) if avg_pct > 0 else 1000

    # Performance-weighted allocation per signal ($333.33 base)
    positive_coins = [c for c in coin_pnl if coin_pnl[c] > 0]
    if not positive_coins:
        positive_coins = list(coin_pnl.keys())

    total_pos = sum(abs(coin_pnl.get(c, 0)) for c in positive_coins) or 1
    alloc_lines = []
    for c in sorted(positive_coins):
        perf = coin_pnl.get(c, 0.0)
        weight = abs(perf) / total_pos
        pct = max(5, round(weight * 100))
        dollars_per_signal = round(pct * 3.3333)
        scaled_net = perf * scale_factor
        alloc_lines.append(f"• {c}: {pct}% (~${dollars_per_signal} per signal)  [scaled hist net ${scaled_net:+.2f}]")

    return (
        f"📈 SCALING PROJECTIONS (last {len(recent)} trades / ~{int(days)} days)\n"
        f"Win rate: {win_rate*100:.0f}% | Avg net/trade (scaled to $333.33): ${scaled_avg_net:+.2f}\n"
        f"$1000 account (3 signals) → 30d est: ${proj_30d:.0f} | 90d est: ${proj_90d:.0f}\n\n"
        f"💰 RECOMMENDED SIGNAL ALLOCATIONS (performance-weighted, $333.33 base):\n" + "\n".join(alloc_lines) +
        "\n\n(Allocations adjust automatically as new tickers appear and performance data updates.)"
    )


def build_status_report(title: str = "📊 BOT STATUS REPORT") -> str:
    state = config.info.user_state(config.MAIN_ADDRESS)
    equity, withdrawable = get_account_balances(state)

    pos_lines = []
    for item in state.get("assetPositions", []):
        pos = item.get("position", {})
        szi = float(pos.get("szi", 0))
        if szi != 0:
            side = "LONG" if szi > 0 else "SHORT"
            pos_lines.append(
                f"• {pos.get('coin')} {side}: {abs(szi)} @ ${float(pos.get('entryPx', 0))} "
                f"(uPnL: ${float(pos.get('unrealizedPnl', 0)):+.2f})"
            )

    pos_text = "\n".join(pos_lines) if pos_lines else "• No open positions"
    days_left = get_days_until_expiry()
    expiry_line = f"{days_left} days left ({config.API_EXPIRY_STR})" if days_left >= 0 else "Unknown"
    if 0 <= days_left <= 7:
        expiry_line += " ⚠️ RENEW SOON!"

    mode = "⏸ PAUSED" if config.BOT_PAUSED else "🟢 ACTIVE"
    net = "Testnet" if config.USE_TESTNET else "Mainnet"
    size_txt = f"${config.OVERRIDE_USD_AMOUNT:.2f} (Telegram override)" if config.OVERRIDE_USD_AMOUNT else "TradingView JSON default"
    blocked_txt = ", ".join(sorted(config.BLOCKED_COINS)) if config.BLOCKED_COINS else "None"
    lev_txt = format_leverage_summary()
    detected_txt = ", ".join(get_live_alert_coins()) or "None detected yet"

    projection = build_scaling_projection()

    return (
        f"{title}\nState: {mode} ({net})\nTrade Size: {size_txt}\n"
        f"Live Alert Tickers: {detected_txt}\n"
        f"Leverage Overrides: {lev_txt}\n"
        f"Paused Coins: {blocked_txt}\n"
        f"Account Equity: ${equity:.2f}\nAvailable Margin: ${withdrawable:.2f}\n\n"
        f"{projection}\n\n"
        f"Open Positions:\n{pos_text}\n\n🔑 API Key Expiry: {expiry_line}"
    )


async def execute_trade_task(data: dict, send_telegram):
    """Handles incoming TradingView webhook and executes the trade."""
    try:
        coin = str(data.get("coin", "")).upper().strip()
        if not coin or coin in config.BLOCKED_COINS:
            await send_telegram(f"⚠️ Trade ignored for {coin or 'unknown'} (blocked or invalid).")
            return

        side = str(data.get("side", "")).lower()
        if side not in ("buy", "sell"):
            await send_telegram("⚠️ Invalid side in webhook payload.")
            return

        # Apply leverage override if set
        if coin in config.LEVERAGE_SETTINGS:
            try:
                config.exchange.update_leverage(config.LEVERAGE_SETTINGS[coin], coin, is_cross=True)
            except Exception as e:
                print(f"Leverage sync warning for {coin}: {e}")

        # Determine size (override or from payload)
        usd_size = config.OVERRIDE_USD_AMOUNT or float(data.get("usd_size", 50))
        px = float(data.get("price", 0)) or None

        # Execute market order
        is_buy = side == "buy"
        result = config.exchange.market_open(coin, is_buy, usd_size, px, reduce_only=False)

        if result and "filled" in str(result).lower():
            await send_telegram(f"✅ {side.upper()} {coin} executed (~${usd_size:.2f})")
        else:
            await send_telegram(f"⚠️ {side.upper()} {coin} order sent but no fill confirmation.")
    except Exception as e:
        await send_telegram(f"❌ Trade execution error for {coin}: {repr(e)}")