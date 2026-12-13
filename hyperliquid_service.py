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
    discovered: list[str] = []

    def add_coin(c: str | None):
        if not c:
            return
        sym = str(c).strip().upper()
        if sym and sym not in discovered:
            discovered.append(sym)

    for coin, _ts in sorted(config.ACTIVE_ALERT_COINS.items(), key=lambda x: x[1], reverse=True):
        add_coin(coin)

    for coin in sorted(config.LEVERAGE_SETTINGS.keys()):
        add_coin(coin)
    for coin in sorted(config.BLOCKED_COINS):
        add_coin(coin)

    try:
        state = config.info.user_state(config.MAIN_ADDRESS)
        for item in state.get("assetPositions", []):
            pos = item.get("position", {})
            if float(pos.get("szi", 0)) != 0:
                add_coin(pos.get("coin"))
    except Exception as e:
        print("Live position coin discovery error:", repr(e))

    try:
        for f in config.info.user_fills(config.MAIN_ADDRESS)[:40]:
            add_coin(f.get("coin"))
    except Exception as e:
        print("Recent fills coin discovery error:", repr(e))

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
    margin_summary = state.get("marginSummary", {})
    perps_equity = float(margin_summary.get("accountValue", 0))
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


def build_actual_pnl_report() -> str:
    """Section 1: Real P&L from actual trades taken"""
    try:
        fills = config.info.user_fills(config.MAIN_ADDRESS)
    except Exception as e:
        return f"📈 ACTUAL P&L (Real Trades)\nError fetching fills: {e}"

    closed = [f for f in fills if float(f.get("closedPnl", 0)) != 0]
    if not closed:
        return "📈 ACTUAL P&L (Real Trades)\nNo closed trades yet."

    total_net = 0.0
    wins = 0
    lines = []
    for f in closed[:15]:
        net = float(f.get("closedPnl", 0)) - float(f.get("fee", 0))
        total_net += net
        if net > 0:
            wins += 1
        lines.append(f"• {f['coin']} {f['side']} | Net: ${net:+.2f}")

    win_rate = (wins / len(closed) * 100) if closed else 0
    return (
        f"📈 ACTUAL P&L (Real Trades - Current Wallet)\n"
        f"Total Net PnL: ${total_net:+.2f} | Win Rate: {win_rate:.0f}%\n\n" +
        "\n".join(lines)
    )


def build_333_projection() -> str:
    """Section 2: Projected P&L if every trade was taken at exactly $333"""
    try:
        fills = config.info.user_fills(config.MAIN_ADDRESS)
    except Exception as e:
        return f"📊 $333 PER TRADE PROJECTION\nError: {e}"

    closed = [f for f in fills if float(f.get("closedPnl", 0)) != 0]
    if not closed:
        return "📊 $333 PER TRADE PROJECTION\nNo closed trades to project."

    total_scaled = 0.0
    for f in closed:
        net = float(f.get("closedPnl", 0)) - float(f.get("fee", 0))
        notional = float(f.get("sz", 0)) * float(f.get("px", 0))
        if notional > 0:
            pct = net / notional
            total_scaled += pct * 333

    return (
        f"📊 $333 PER TRADE PROJECTION\n"
        f"If every historical trade was taken at $333:\n"
        f"Projected Net PnL: ${total_scaled:+.2f}"
    )


# Hyperliquid userFills `time` is unix epoch milliseconds.
_MS_PER_DAY = 24 * 60 * 60 * 1000
_MIN_PROJECTION_DAYS = 1.0


def _fill_number(fill: dict, key: str) -> float:
    raw = fill.get(key, 0)
    if raw is None or raw == "":
        return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _is_closing_fill(fill: dict) -> bool:
    return _fill_number(fill, "closedPnl") != 0.0


def _elapsed_days(fills: list[dict]) -> tuple[float, float]:
    """Return (span_days, days_used) from userFills `time` values.

    days_used is the span from the earliest fill to the latest, floored at
    1 day so a few hours of history is not treated as a full daily rate.
    """
    times: list[float] = []
    for fill in fills:
        raw = fill.get("time")
        if raw is None or raw == "":
            continue
        try:
            times.append(float(raw))
        except (TypeError, ValueError):
            continue
    if len(times) < 2:
        return 0.0, _MIN_PROJECTION_DAYS
    span_ms = max(times) - min(times)
    if span_ms <= 0:
        return 0.0, _MIN_PROJECTION_DAYS
    span_days = span_ms / _MS_PER_DAY
    return span_days, max(_MIN_PROJECTION_DAYS, span_days)


def _projection_net_pnl(fills: list[dict]) -> float:
    """Realized closedPnl minus `fee` on every fill.

    Entry legs have closedPnl == 0 but still pay a fee. `fee` already
    includes builderFee, so that field is not subtracted again.
    """
    return sum(_fill_number(fill, "closedPnl") - _fill_number(fill, "fee") for fill in fills)


def _closing_activity_phrase(closing: list[dict]) -> str:
    """Describe closing fills without calling each partial a separate trade.

    userFills returns one record per fill. Partial fills of one order share
    `oid` and each have their own `tid`, so len(closing) is a fill count.
    """
    count = len(closing)
    fill_word = "fill" if count == 1 else "fills"
    phrase = f"{count} closing {fill_word}"
    seen: set = set()
    for fill in closing:
        if "oid" not in fill or fill.get("oid") is None:
            return phrase
        seen.add(fill.get("oid"))
    if len(seen) != count:
        order_word = "order" if len(seen) == 1 else "orders"
        phrase = f"{phrase} across {len(seen)} {order_word}"
    return phrase


def _days_of_data_phrase(span_days: float, days_used: float) -> str:
    if span_days < _MIN_PROJECTION_DAYS:
        return "1 day of data (1-day floor)"
    shown = round(days_used, 2)
    if abs(shown - round(shown)) < 1e-9:
        n = int(round(shown))
        unit = "day" if n == 1 else "days"
        return f"{n} {unit} of data"
    text = f"{shown:.2f}".rstrip("0").rstrip(".")
    return f"{text} days of data"


def _format_4week_projection(fills) -> str:
    try:
        history = list(fills or [])
    except TypeError:
        history = []

    closing = [fill for fill in history if _is_closing_fill(fill)]
    if not closing:
        return "📅 4-WEEK PROJECTION\nNo closed trades to project yet."

    total_net = _projection_net_pnl(history)
    span_days, days_used = _elapsed_days(history)
    daily_avg = total_net / days_used
    projected_28d = daily_avg * 28

    return (
        f"📅 4-WEEK PROJECTION\n"
        f"Based on {_closing_activity_phrase(closing)} over {_days_of_data_phrase(span_days, days_used)}:\n"
        f"Daily Avg PnL: ${daily_avg:+.2f}\n"
        f"28-day projection: ${projected_28d:+.2f}\n"
        f"⚠️ Extrapolation only. Accuracy will improve significantly once 4+ weeks of data is available."
    )


def build_4week_projection() -> str:
    """28-day run-rate from realized PnL minus every fill fee.

    Days of data are the span of userFills `time` (unix ms), with a 1-day
    floor. Entry fees are included here because this figure is an aggregate.
    build_actual_pnl_report and build_333_projection still attribute exit-leg
    fees on each closing fill: entry fees do not sit on that fill, and folding
    them into those per-close lines would need open/close matching.
    """
    try:
        fills = config.info.user_fills(config.MAIN_ADDRESS)
    except Exception as e:
        return f"📅 4-WEEK PROJECTION\nError: {e}"
    return _format_4week_projection(fills)


def build_1000_weighting() -> str:
    """Section 3: Recommended allocation weights for $1000 per trade"""
    try:
        fills = config.info.user_fills(config.MAIN_ADDRESS)
    except Exception:
        return "💡 $1000 ALLOCATION RECOMMENDATION\nUnable to fetch history."

    closed = [f for f in fills if float(f.get("closedPnl", 0)) != 0]
    if not closed:
        return "💡 $1000 ALLOCATION RECOMMENDATION\nNot enough trade history yet."

    coin_stats = {}
    for f in closed:
        c = f.get("coin", "").upper()
        net = float(f.get("closedPnl", 0)) - float(f.get("fee", 0))
        if c not in coin_stats:
            coin_stats[c] = {"net": 0.0, "trades": 0, "wins": 0}
        coin_stats[c]["net"] += net
        coin_stats[c]["trades"] += 1
        if net > 0:
            coin_stats[c]["wins"] += 1

    scores = {}
    for c, s in coin_stats.items():
        if s["trades"] == 0:
            continue
        wr = s["wins"] / s["trades"]
        scores[c] = max(0.1, s["net"] * wr)

    if not scores:
        return "💡 $1000 ALLOCATION RECOMMENDATION\nNo usable performance data."

    total_score = sum(scores.values())
    lines = []
    for c, score in sorted(scores.items(), key=lambda x: x[1], reverse=True):
        weight = (score / total_score) * 1000
        lines.append(f"• {c}: ${weight:.0f} per trade")

    return "💡 $1000 ALLOCATION RECOMMENDATION\n" + "\n".join(lines)


def build_scaling_projection(current_equity: float = 0.0, target_bankroll: float = 1000.0) -> str:
    """Returns all three sections cleanly + new 4-week projection"""
    actual = build_actual_pnl_report()
    proj333 = build_333_projection()
    weight = build_1000_weighting()
    four_week = build_4week_projection()
    return f"{actual}\n\n{proj333}\n\n{weight}\n\n{four_week}"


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


def build_weekly_pnl_report() -> str:
    """Sunday 10:00 UK automated weekly P&L report with per-coin breakdown"""
    try:
        fills = config.info.user_fills(config.MAIN_ADDRESS)
    except Exception as e:
        return f"📅 WEEKLY P&L REPORT\nError fetching fills: {e}"

    closed = [f for f in fills if float(f.get("closedPnl", 0)) != 0]
    if not closed:
        return "📅 WEEKLY P&L REPORT\nNo closed trades this week yet."

    coin_stats = {}
    for f in closed:
        c = f.get("coin", "").upper()
        net = float(f.get("closedPnl", 0)) - float(f.get("fee", 0))
        side = f.get("side", "")
        if c not in coin_stats:
            coin_stats[c] = {"net": 0.0, "trades": 0, "wins": 0, "long_net": 0.0, "short_net": 0.0}
        coin_stats[c]["net"] += net
        coin_stats[c]["trades"] += 1
        if net > 0:
            coin_stats[c]["wins"] += 1
        if side == "B":
            coin_stats[c]["long_net"] += net
        else:
            coin_stats[c]["short_net"] += net

    lines = []
    total_net = 0.0
    for c, s in sorted(coin_stats.items()):
        wr = (s["wins"] / s["trades"] * 100) if s["trades"] > 0 else 0
        total_net += s["net"]
        lines.append(
            f"• {c}: ${s['net']:+.2f} | Win Rate: {wr:.0f}% | Long: ${s['long_net']:+.2f} | Short: ${s['short_net']:+.2f}"
        )

    return (
        f"📅 WEEKLY P&L REPORT (Sunday 10:00 UK)\n"
        f"Total Net PnL: ${total_net:+.2f}\n\n" +
        "\n".join(lines)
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
            sl_lim = round_hl_price(sl_trig * (1.05 if is_buy else 0.95), decimals)
            sl_res = config.exchange.order(coin, not is_buy, size, sl_lim, {"trigger": {"triggerPx": sl_trig, "isMarket": True, "tpsl": "sl"}}, reduce_only=True)
            sl_text = f"${sl_trig} (-{sl_percent}%) -> {sl_res.get('response', {}).get('data', {}).get('statuses', [sl_res])[0]}"

        await notify_fn(
            f"✅ {position.upper()} {coin} @ ~${entry_price}\n"
            f"Size: {size} | Leverage: {lev_note}\n"
            f"TP: {tp_text} | SL: {sl_text}"
        )
    except Exception as e:
        await notify_fn(f"❌ Trade error for {data.get('coin')}: {str(e)}")