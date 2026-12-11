import time
import xml.etree.ElementTree as ET
from datetime import datetime, date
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


def build_scaling_projection(current_equity: float = 0.0, target_bankroll: float = 1000.0) -> str:
    """
    Simulates a $1,000 bankroll split evenly across all active alerts/coins (e.g., $333.33 across 3 alerts,
    $200.00 across 5 alerts) using full past closed trade history, then computes performance-weighted
    equity allocations per coin.
    """
    try:
        fills = config.info.user_fills(config.MAIN_ADDRESS)
    except Exception as e:
        return f"📈 $1,000 SCALING SIMULATION\nUnable to fetch trade history: {e}"

    closed_fills = [f for f in fills if float(f.get("closedPnl", 0)) != 0]

    # Active unblocked coins (fallback to discovered coins or 3 default slots)
    all_coins = get_live_alert_coins()
    active_coins = [c for c in all_coins if c not in config.BLOCKED_COINS]
    if not active_coins:
        active_coins = all_coins if all_coins else ["LINK", "BNB", "ZEC"]

    num_alerts = len(active_coins)
    even_alloc = target_bankroll / num_alerts

    if not closed_fills:
        alloc_lines = [
            f"• {c}: {100.0 / num_alerts:.1f}% (${even_alloc:.2f}/trade) — awaiting closed trade data"
            for c in active_coins
        ]
        return (
            f"📈 $1,000 SCALING SIMULATION ({num_alerts} Active Alerts @ ${even_alloc:.2f} each)\n"
            f"No closed trades recorded yet to project scaled PnL.\n\n"
            f"💡 ADVISED EQUITY SPLIT ($1,000 Bankroll):\n" + "\n".join(alloc_lines)
        )

    # Aggregate complete historical stats across all closed fills
    coin_stats: dict[str, dict] = {
        c: {"net": 0.0, "gross_win": 0.0, "gross_loss": 0.0, "trades": 0, "wins": 0, "scaled_net": 0.0}
        for c in active_coins
    }

    total_actual_net = 0.0
    total_scaled_net = 0.0
    total_wins = 0
    total_gross_win = 0.0
    total_gross_loss = 0.0

    for f in closed_fills:
        c = str(f.get("coin", "")).upper()
        pnl = float(f.get("closedPnl", 0))
        fee = float(f.get("fee", 0))
        net = pnl - fee

        sz = float(f.get("sz", 0))
        px = float(f.get("px", 0))
        notional = sz * px

        # Scale each trade's return % onto the even-split $1,000 allocation ($333.33 for 3 alerts, $200 for 5, etc.)
        if notional > 0:
            trade_return_pct = net / notional
            scaled_trade_net = trade_return_pct * even_alloc
        elif current_equity > 0:
            scaled_trade_net = net * (target_bankroll / current_equity)
        else:
            scaled_trade_net = net * (even_alloc / 50.0)

        total_actual_net += net
        total_scaled_net += scaled_trade_net
        if net > 0:
            total_wins += 1
            total_gross_win += net
        else:
            total_gross_loss += abs(net)

        if c not in coin_stats:
            coin_stats[c] = {"net": 0.0, "gross_win": 0.0, "gross_loss": 0.0, "trades": 0, "wins": 0, "scaled_net": 0.0}

        coin_stats[c]["net"] += net
        coin_stats[c]["scaled_net"] += scaled_trade_net
        coin_stats[c]["trades"] += 1
        if net > 0:
            coin_stats[c]["wins"] += 1
            coin_stats[c]["gross_win"] += net
        else:
            coin_stats[c]["gross_loss"] += abs(net)

    n_trades = len(closed_fills)
    win_rate = (total_wins / n_trades) * 100.0
    profit_factor = (total_gross_win / total_gross_loss) if total_gross_loss > 0 else float("inf")
    pf_str = f"{profit_factor:.2f}" if profit_factor != float("inf") else "∞"
    avg_scaled_trade = total_scaled_net / n_trades
    projected_ending_equity = target_bankroll + total_scaled_net
    roi_pct = (total_scaled_net / target_bankroll) * 100.0

    # Performance-weighted allocation scoring across active coins
    # Score blends scaled net PnL, win rate, and profit factor with a 5% defensive floor for active coins
    raw_scores: dict[str, float] = {}
    for c in active_coins:
        st = coin_stats.get(c, {"net": 0.0, "gross_win": 0.0, "gross_loss": 0.0, "trades": 0, "wins": 0, "scaled_net": 0.0})
        if st["trades"] == 0:
            raw_scores[c] = 1.0  # Neutral baseline weight for brand-new alerts
        else:
            c_wr = st["wins"] / st["trades"]
            c_pf = (st["gross_win"] / st["gross_loss"]) if st["gross_loss"] > 0 else (2.5 if st["gross_win"] > 0 else 0.2)
            c_pf = min(c_pf, 4.0)
            pnl_factor = max(0.15, 1.0 + (st["scaled_net"] / even_alloc))
            raw_scores[c] = max(0.05, pnl_factor * (0.5 + c_wr) * (0.5 + 0.5 * c_pf))

    score_sum = sum(raw_scores.values()) or 1.0
    min_floor_pct = 5.0 if num_alerts <= 10 else (50.0 / num_alerts)
    remaining_pct = max(0.0, 100.0 - (min_floor_pct * num_alerts))

    allocations: dict[str, float] = {}
    for c in active_coins:
        allocations[c] = min_floor_pct + (raw_scores[c] / score_sum) * remaining_pct

    # Sort advised coins highest allocation first
    sorted_active = sorted(active_coins, key=lambda x: allocations[x], reverse=True)
    alloc_lines = []
    for c in sorted_active:
        pct = allocations[c]
        usd_alloc = (pct / 100.0) * target_bankroll
        st = coin_stats[c]
        if st["trades"] > 0:
            c_wr = (st["wins"] / st["trades"]) * 100.0
            tag = "⬆️ Overweight" if usd_alloc > even_alloc * 1.05 else ("⬇️ Underweight" if usd_alloc < even_alloc * 0.95 else "➡️ Even")
            alloc_lines.append(
                f"• {c}: {pct:.1f}% (${usd_alloc:.2f}/trade) {tag} | "
                f"{st['trades']} trades, {c_wr:.0f}% WR, Scaled PnL: ${st['scaled_net']:+.2f}"
            )
        else:
            alloc_lines.append(
                f"• {c}: {pct:.1f}% (${usd_alloc:.2f}/trade) 🆕 No closed trades yet"
            )

    best_coin = sorted_active[0]
    worst_coin = sorted_active[-1]
    advice_note = (
        f"Shift capital toward {best_coin} (${(allocations[best_coin]/100)*target_bankroll:.2f}) "
        f"and keep {worst_coin} (${(allocations[worst_coin]/100)*target_bankroll:.2f}) capped until its win rate/PnL improves."
        if num_alerts > 1 else
        f"Allocate ${target_bankroll:.2f} to {best_coin} or add more alert tickers to diversify."
    )

    return (
        f"📈 $1,000 SCALING SIMULATION ({n_trades} All-Time Closed Trades)\n"
        f"Even Split Baseline: {num_alerts} alerts × ${even_alloc:.2f}/trade\n"
        f"Simulated Net PnL: ${total_scaled_net:+.2f} ({roi_pct:+.1f}%) → Est. Equity: ${projected_ending_equity:.2f}\n"
        f"Win Rate: {win_rate:.1f}% | Profit Factor: {pf_str} | Avg/Trade: ${avg_scaled_trade:+.2f}\n\n"
        f"💡 ADVISED PERFORMANCE WEIGHTAGE ($1,000 Bankroll):\n"
        + "\n".join(alloc_lines)
        + f"\n🧭 Strategy Advice: {advice_note}"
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

    scaling_section = build_scaling_projection(current_equity=equity, target_bankroll=1000.0)

    return (
        f"{title}\nState: {mode} ({net})\nTrade Size: {size_txt}\n"
        f"Live Alert Tickers: {detected_txt}\n"
        f"Leverage Overrides: {lev_txt}\n"
        f"Paused Coins: {blocked_txt}\n"
        f"Account Equity: ${equity:.2f}\nAvailable Margin: ${withdrawable:.2f}\n\n"
        f"Open Positions:\n{pos_text}\n\n"
        f"{scaling_section}\n\n"
        f"🔑 API Key Expiry: {expiry_line}"
    )


def build_history_report() -> str:
    fills = config.info.user_fills(config.MAIN_ADDRESS)
    if not fills:
        return "📈 RECENT TRADE HISTORY\nNo completed fills found yet."

    # Only include realized closes (ignore pure entry fills)
    closed_fills = [f for f in fills if float(f.get("closedPnl", 0)) != 0][:20]
    if not closed_fills:
        return "📈 RECENT TRADE HISTORY\nNo closed trades found yet (only entries)."

    lines, total_pnl, wins = [], 0.0, 0
    for f in closed_fills:
        side = "BUY" if f.get("side") == "B" else "SELL"
        pnl, fee = float(f.get("closedPnl", 0)), float(f.get("fee", 0))
        net = pnl - fee
        total_pnl += net
        wins += 1 if net > 0 else 0

        sz = float(f.get("sz", 0))
        px = float(f.get("px", 0))
        entry_value = sz * px
        pct = (net / entry_value * 100) if entry_value > 0 else 0.0

        lines.append(
            f"• {f.get('coin')} {side} {sz} @ ${px} | Net PnL: ${net:+.2f} ({pct:+.1f}%)"
        )

    win_rate = f"{(wins / len(closed_fills) * 100):.0f}%"
    return (
        f"📈 LAST {len(closed_fills)} CLOSED TRADES\n"
        f"Realised Net PnL: ${total_pnl:+.2f} | Win Rate: {win_rate}\n\n"
        + "\n".join(lines)
    )


async def build_news_report() -> str:
    priority_items = []
    general_items = []
    seen_titles = set()
    dynamic_kw = tuple(c.lower() for c in get_live_alert_coins()) + WATCH_KEYWORDS

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        for source_name, feed_url in NEWS_FEEDS:
            try:
                resp = await client.get(feed_url, headers={"User-Agent": "Mozilla/5.0"})
                if resp.status_code != 200:
                    continue
                root = ET.fromstring(resp.text)
                for item in root.findall(".//item")[:6]:
                    title_el = item.find("title")
                    if title_el is None or not title_el.text:
                        continue
                    title = " ".join(title_el.text.strip().split())
                    key = title.lower()
                    if key in seen_titles:
                        continue
                    seen_titles.add(key)

                    entry = f"• [{source_name}] {title}"
                    if any(kw in key for kw in dynamic_kw):
                        priority_items.append(entry)
                    else:
                        general_items.append(entry)
            except Exception as e:
                print(f"News feed error ({source_name}):", repr(e))

    selected = (priority_items + general_items)[:8]
    if not selected:
        return "📰 CRYPTO NEWS DIGEST\nUnable to fetch headlines right now. Try again shortly."

    coins_label = ", ".join(get_live_alert_coins()) or "LINK, BNB, ZEC"
    return (
        "📰 CRYPTO NEWS DIGEST\n"
        f"(Prioritising {coins_label} & Major Market Movers)\n\n"
        + "\n".join(selected)
    )


async def pause_underperforming_coin() -> str:
    fills = config.info.user_fills(config.MAIN_ADDRESS)[:40]
    coin_net: dict[str, float] = {}
    for f in fills:
        c = f.get("coin")
        if not c or c in config.BLOCKED_COINS:
            continue
        net = float(f.get("closedPnl", 0)) - float(f.get("fee", 0))
        coin_net[c] = coin_net.get(c, 0.0) + net

    for item in config.info.user_state(config.MAIN_ADDRESS).get("assetPositions", []):
        pos = item.get("position", {})
        c = pos.get("coin")
        if c and c not in config.BLOCKED_COINS and float(pos.get("szi", 0)) != 0:
            coin_net[c] = coin_net.get(c, 0.0) + float(pos.get("unrealizedPnl", 0))

    if not coin_net:
        return "ℹ️ No active unblocked coins found to evaluate."

    worst_coin = min(coin_net, key=coin_net.get)
    worst_val = coin_net[worst_coin]
    config.BLOCKED_COINS.add(worst_coin)
    return (
        f"⏸ PAUSED UNDERPERFORMING COIN: {worst_coin}\n"
        f"Recent Net Performance (Realised + uPnL - Fees): ${worst_val:+.2f}\n"
        f"Blocked Coins: {', '.join(sorted(config.BLOCKED_COINS))}\n"
        f"Profitable coins will continue trading normally. Use /unblock {worst_coin} to re-enable."
    )


async def close_worst_position() -> str:
    try:
        losers = []
        for item in config.info.user_state(config.MAIN_ADDRESS).get("assetPositions", []):
            pos = item.get("position", {})
            szi = float(pos.get("szi", 0))
            upnl = float(pos.get("unrealizedPnl", 0))
            if szi != 0 and upnl < 0:
                losers.append((upnl, pos["coin"]))
        if not losers:
            return "✅ No losing positions open right now. Winning positions left untouched."
        losers.sort(key=lambda x: x[0])
        worst_pnl, worst_coin = losers[0]
        cancel_open_orders_for_coin(worst_coin)
        config.exchange.market_close(worst_coin)
        return f"🚨 Closed worst losing position: {worst_coin} (uPnL: ${worst_pnl:+.2f}).\nAll other positions left open."
    except Exception as e:
        return f"❌ Error closing worst position: {str(e)}"


async def close_all_positions() -> str:
    try:
        for order in config.info.open_orders(config.MAIN_ADDRESS):
            config.exchange.cancel(order["coin"], order["oid"])
        closed = []
        for item in config.info.user_state(config.MAIN_ADDRESS).get("assetPositions", []):
            pos = item.get("position", {})
            if float(pos.get("szi", 0)) != 0:
                config.exchange.market_close(pos["coin"])
                closed.append(pos["coin"])
        return f"🚨 Emergency Close-All executed!\nClosed: {', '.join(closed)}" if closed else "🚨 No open positions found (all open orders cleared)."
    except Exception as e:
        return f"❌ Error during Close-All: {str(e)}"


async def execute_trade_task(data: dict, notify_fn):
    try:
        coin = data["coin"].upper()
        config.ACTIVE_ALERT_COINS[coin] = time.time()
        position = data["position"].lower()
        usd_amount = config.OVERRIDE_USD_AMOUNT if config.OVERRIDE_USD_AMOUNT is not None else float(data["usd_amount"])
        tp_percent = float(data.get("tp_percent", 0))
        sl_percent = float(data.get("sl_percent", 0))

        if position == "flat":
            cancel_open_orders_for_coin(coin)
            result = config.exchange.market_close(coin)
            await notify_fn(f"✅ CLOSED {coin} & cleared orders\nStatus: {result.get('status', 'ok') if isinstance(result, dict) else 'ok'}")
            return

        if config.BOT_PAUSED:
            await notify_fn(f"⏸ Ignored {position.upper()} {coin} entry because bot is PAUSED.")
            return

        if coin in config.BLOCKED_COINS:
            await notify_fn(f"⏸ Ignored {position.upper()} {coin} entry because {coin} is in BLOCKED_COINS. Send /unblock {coin} to re-enable.")
            return

        cancel_open_orders_for_coin(coin)
        config.exchange.market_close(coin)

        lev_note = "Default"
        if coin in config.LEVERAGE_SETTINGS:
            target_lev = config.LEVERAGE_SETTINGS[coin]
            config.exchange.update_leverage(target_lev, coin, is_cross=True)
            lev_note = f"{target_lev}x (Cross)"

        live_price = float(config.info.all_mids()[coin])
        decimals = get_coin_decimals(coin)
        size = round(usd_amount / live_price, decimals)
        if size * live_price < 10.2:
            size = round(10.5 / live_price, decimals)

        is_buy = (position == "long")
        result = config.exchange.market_open(coin, is_buy, size, None, 0.01)

        entry_price = live_price
        try:
            statuses = result["response"]["data"]["statuses"]
            if statuses and "filled" in statuses[0]:
                entry_price = float(statuses[0]["filled"]["avgPx"])
        except Exception:
            pass

        tp_text, sl_text = "None", "None"
        if tp_percent > 0:
            raw_tp = entry_price * (1 + tp_percent / 100) if is_buy else entry_price * (1 - tp_percent / 100)
            tp_trig = round_hl_price(raw_tp, decimals)
            tp_lim = round_hl_price(tp_trig * (0.95 if is_buy else 1.05), decimals)
            tp_res = config.exchange.order(coin, not is_buy, size, tp_lim, {"trigger": {"triggerPx": tp_trig, "isMarket": True, "tpsl": "tp"}}, reduce_only=True)
            tp_text = f"${tp_trig} (+{tp_percent}%) -> {tp_res.get('response', {}).get('data', {}).get('statuses', [tp_res])[0]}"

        if sl_percent > 0:
            raw_sl = entry_price * (1 - sl_percent / 100) if is_buy else entry_price * (1 + sl_percent / 100)
            sl_trig = round_hl_price(raw_sl, decimals)
            sl_lim = round_hl_price(sl_trig * (0.95 if is_buy else 1.05), decimals)
            sl_res = config.exchange.order(coin, not is_buy, size, sl_lim, {"trigger": {"triggerPx": sl_trig, "isMarket": True, "tpsl": "sl"}}, reduce_only=True)
            sl_text = f"${sl_trig} (-{sl_percent}%) -> {sl_res.get('response', {}).get('data', {}).get('statuses', [sl_res])[0]}"

        await notify_fn(
            f"🚀 OPENED {position.upper()} {coin}\n"
            f"Size: {size} {coin} (~${usd_amount:.2f}) | Leverage: {lev_note}\n"
            f"Fill Price: ${entry_price}\n"
            f"🎯 Native TP: {tp_text}\n"
            f"🛑 Native SL: {sl_text}"
        )
    except Exception as e:
        await notify_fn(f"❌ BOT ERROR on {data.get('coin', 'UNKNOWN')}: {str(e)}")
