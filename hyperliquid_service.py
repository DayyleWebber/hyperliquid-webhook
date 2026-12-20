import asyncio
import json
import time
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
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

# Short TTL so a Status press, a Projections press, and a Grok turn share one
# snapshot instead of each repeating user_state / user_fills.
ACCOUNT_CACHE_TTL = 15.0
NEWS_CACHE_TTL = 12 * 60
_META_TTL = 10 * 60
UNAUTH_ALERT_INTERVAL = 600.0

_state_cache: tuple[float, dict] | None = None
_fills_cache: tuple[float, list] | None = None
_spot_cache: tuple[float, dict] | None = None
_meta_cache: tuple[float, dict] | None = None
_news_cache: tuple[float, str] | None = None
_coin_locks: dict[str, asyncio.Lock] = {}
_unauth_last_sent: float | None = None
_unauth_suppressed = 0


def clear_account_cache() -> None:
    global _state_cache, _fills_cache, _spot_cache, _meta_cache
    _state_cache = None
    _fills_cache = None
    _spot_cache = None
    _meta_cache = None


def clear_news_cache() -> None:
    global _news_cache
    _news_cache = None


def clear_coin_locks() -> None:
    _coin_locks.clear()


def reset_unauthorized_alerts() -> None:
    global _unauth_last_sent, _unauth_suppressed
    _unauth_last_sent = None
    _unauth_suppressed = 0


def next_unauthorized_webhook_alert(now: float | None = None) -> str | None:
    """Return a Telegram alert, or None when this attempt is folded into a later one.

    The first attempt alerts immediately. Further attempts in the next 10 minutes
    are counted and included on the next alert that is actually sent.
    """
    global _unauth_last_sent, _unauth_suppressed
    now = time.time() if now is None else now
    if _unauth_last_sent is None or now - _unauth_last_sent >= UNAUTH_ALERT_INTERVAL:
        suppressed = _unauth_suppressed
        _unauth_suppressed = 0
        _unauth_last_sent = now
        if suppressed:
            return (
                "⚠️ Blocked an unauthorized webhook attempt. "
                f"{suppressed} more attempt(s) were suppressed since the last alert."
            )
        return "⚠️ Blocked unauthorized webhook attempt."
    _unauth_suppressed += 1
    return None


def _persist_state() -> None:
    fn = getattr(config, "persist_runtime_state", None)
    if callable(fn):
        try:
            fn()
        except Exception as exc:
            print("State persist error:", repr(exc))


async def call_hl(fn, /, *args, **kwargs):
    """Run one blocking Hyperliquid SDK call off the event loop."""
    timeout = float(getattr(config, "HL_HTTP_TIMEOUT", 10) or 10) + 2
    try:
        return await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=timeout)
    except asyncio.TimeoutError as exc:
        name = getattr(fn, "__name__", "call")
        raise TimeoutError(f"Hyperliquid {name} timed out after {timeout:.0f}s") from exc


def lock_for_coin(coin: str) -> asyncio.Lock:
    key = str(coin).upper()
    lock = _coin_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _coin_locks[key] = lock
    return lock


@asynccontextmanager
async def _hold_coin_locks(coins):
    locks = [lock_for_coin(c) for c in sorted({str(c).upper() for c in coins if c})]
    for lock in locks:
        await lock.acquire()
    try:
        yield
    finally:
        for lock in reversed(locks):
            lock.release()


def _order_statuses(result) -> list:
    if not isinstance(result, dict):
        return []
    response = result.get("response")
    if not isinstance(response, dict):
        return []
    data = response.get("data")
    if not isinstance(data, dict):
        return []
    statuses = data.get("statuses")
    return statuses if isinstance(statuses, list) else []


def hl_action_error(result) -> str | None:
    """Return the exchange error text when an order or leverage update failed."""
    if not isinstance(result, dict):
        return None
    if "error" in result and "status" not in result and "response" not in result:
        return str(result.get("error"))
    status = str(result.get("status", "")).lower()
    if status in {"err", "error"}:
        response = result.get("response", "order rejected")
        if isinstance(response, str):
            return response
        return json.dumps(response)[:300]
    for row in _order_statuses(result):
        if isinstance(row, dict) and row.get("error"):
            return str(row["error"])
        if isinstance(row, str) and row:
            return row
    return None


def leverage_accepted(result) -> tuple[bool, str]:
    if not isinstance(result, dict):
        return False, "Hyperliquid returned no confirmation."
    err = hl_action_error(result)
    if err:
        return False, err
    if str(result.get("status", "")).lower() != "ok":
        detail = result.get("response", result)
        text = detail if isinstance(detail, str) else json.dumps(detail)[:300]
        return False, text or "Hyperliquid did not accept the leverage change."
    return True, "Applied on Hyperliquid and saved for future orders."


def filled_avg_px(result, fallback: float) -> tuple[bool, float]:
    for row in _order_statuses(result):
        if isinstance(row, dict) and isinstance(row.get("filled"), dict):
            try:
                return True, float(row["filled"].get("avgPx", fallback))
            except (TypeError, ValueError):
                return True, fallback
    return False, fallback


def describe_trigger_order(result, trigger_px, label: str) -> str:
    """Human-readable TP/SL line. Never echoes the raw response object."""
    if not isinstance(result, dict):
        return f"{label} ${trigger_px} failed (no confirmation from Hyperliquid)"
    err = hl_action_error(result)
    if err:
        return f"{label} ${trigger_px} failed ({err})"
    statuses = _order_statuses(result)
    if not statuses:
        return f"{label} ${trigger_px} accepted"
    status = statuses[0]
    if isinstance(status, dict) and isinstance(status.get("resting"), dict):
        oid = status["resting"].get("oid", "?")
        return f"{label} ${trigger_px} working (order {oid})"
    if isinstance(status, dict) and isinstance(status.get("filled"), dict):
        avg = status["filled"].get("avgPx", "?")
        return f"{label} ${trigger_px} filled @ ${avg}"
    return f"{label} ${trigger_px} accepted"


def cached_user_state(force: bool = False):
    global _state_cache
    now = time.monotonic()
    if not force and _state_cache and now - _state_cache[0] < ACCOUNT_CACHE_TTL:
        return _state_cache[1]
    value = config.info.user_state(config.MAIN_ADDRESS)
    _state_cache = (now, value)
    return value


def cached_user_fills(force: bool = False):
    global _fills_cache
    now = time.monotonic()
    if not force and _fills_cache and now - _fills_cache[0] < ACCOUNT_CACHE_TTL:
        return _fills_cache[1]
    value = config.info.user_fills(config.MAIN_ADDRESS)
    fills = list(value or [])
    _fills_cache = (now, fills)
    return fills


def _cached_spot(force: bool = False):
    global _spot_cache
    now = time.monotonic()
    if not force and _spot_cache and now - _spot_cache[0] < ACCOUNT_CACHE_TTL:
        return _spot_cache[1]
    try:
        spot_state = config.info.spot_user_state(config.MAIN_ADDRESS)
    except Exception as exc:
        print("Spot user state check error:", repr(exc))
        return {}
    if not isinstance(spot_state, dict):
        spot_state = {}
    _spot_cache = (now, spot_state)
    return spot_state


def get_live_alert_coins(state=None, fills=None) -> list[str]:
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

    if state is None:
        try:
            state = cached_user_state()
        except Exception as exc:
            print("Live position coin discovery error:", repr(exc))
            state = None

    positions = state.get("assetPositions", []) if isinstance(state, dict) else []
    if isinstance(positions, list):
        for item in positions:
            if not isinstance(item, dict):
                continue
            pos = item.get("position", {})
            if isinstance(pos, dict) and float(pos.get("szi", 0) or 0) != 0:
                add_coin(pos.get("coin"))

    if fills is None:
        try:
            fills = cached_user_fills()
        except Exception as exc:
            print("Recent fills coin discovery error:", repr(exc))
            fills = []

    try:
        recent = list(fills)[:40]
    except TypeError:
        recent = []
    for fill in recent:
        if isinstance(fill, dict):
            add_coin(fill.get("coin"))

    for coin in config.INITIAL_COINS:
        add_coin(coin)

    return discovered


def get_coin_decimals(coin: str) -> int:
    global _meta_cache
    now = time.monotonic()
    if _meta_cache and now - _meta_cache[0] < _META_TTL:
        meta = _meta_cache[1]
    else:
        meta = config.info.meta()
        _meta_cache = (now, meta)
    for asset in meta["universe"]:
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
    except Exception as exc:
        print(f"Cancel error {coin}:", repr(exc))


def get_days_until_expiry() -> int:
    try:
        return (date.fromisoformat(config.API_EXPIRY_STR) - datetime.now(config.UK_TZ).date()).days
    except Exception:
        return -1


def health_payload() -> dict:
    """Cheap liveness payload. Does not call Hyperliquid."""
    known = getattr(config, "ACTIVE_ALERT_COINS", {}) or {}
    return {
        "status": "Bot is awake and running with Grok Supervisor, Native TP/SL & Telegram Command Centre",
        "paused": bool(config.BOT_PAUSED),
        "blocked_coins": sorted(config.BLOCKED_COINS),
        "leverage_settings": dict(config.LEVERAGE_SETTINGS),
        "override_usd_amount": config.OVERRIDE_USD_AMOUNT,
        "known_alert_coins": sorted(known),
        "api_days_remaining": get_days_until_expiry(),
        "grok_supervisor_enabled": bool(getattr(config, "XAI_API_KEY", "")),
    }


def account_payload() -> dict:
    """Account detail for GET /account. One fresh snapshot, not the health check."""
    state = cached_user_state(force=True)
    try:
        fills = cached_user_fills(force=True)
    except Exception:
        fills = []
    equity, available = get_account_balances(state, force_spot=True)
    payload = health_payload()
    payload.update({
        "equity_usd": equity,
        "available_margin_usd": available,
        "live_alert_coins": get_live_alert_coins(state=state, fills=fills),
    })
    return payload


def format_leverage_summary() -> str:
    if not config.LEVERAGE_SETTINGS:
        return "Exchange Default (No overrides)"
    return ", ".join(f"{c}: {lev}x" for c, lev in sorted(config.LEVERAGE_SETTINGS.items()))


def clear_leverage(coin: str | None = None) -> str:
    if coin is None:
        config.LEVERAGE_SETTINGS.clear()
        _persist_state()
        return "🧹 Cleared all custom leverage overrides."
    name = coin.upper()
    config.LEVERAGE_SETTINGS.pop(name, None)
    _persist_state()
    return (
        f"🧹 Cleared custom leverage override for {name}.\n\n"
        f"Active Overrides: {format_leverage_summary()}"
    )


async def apply_leverage(coin: str, lev: int) -> tuple[bool, str]:
    """Set leverage only after Hyperliquid accepts it."""
    name = str(coin).upper()
    target = int(lev)
    try:
        result = await call_hl(config.exchange.update_leverage, target, name, is_cross=True)
    except Exception as exc:
        return False, (
            f"❌ {name} leverage was not changed. Hyperliquid error: {exc}. "
            "The override was not saved."
        )
    ok, detail = leverage_accepted(result)
    if not ok:
        return False, (
            f"❌ {name} leverage was not changed. Hyperliquid rejected {target}x: {detail}. "
            "The override was not saved."
        )
    config.LEVERAGE_SETTINGS[name] = target
    _persist_state()
    return True, (
        f"✅ {name} leverage set to {target}x (Cross).\n"
        f"{detail}\n\n"
        f"Active Overrides: {format_leverage_summary()}"
    )


def get_account_balances(state: dict, spot_state=None, force_spot: bool = False) -> tuple[float, float]:
    margin_summary = state.get("marginSummary", {}) if isinstance(state, dict) else {}
    perps_equity = float(margin_summary.get("accountValue", 0) or 0)
    perps_withdrawable = float(state.get("withdrawable", margin_summary.get("withdrawable", 0)) or 0) if isinstance(state, dict) else 0.0
    total_margin_used = float(margin_summary.get("totalMarginUsed", 0) or 0)

    spot_usdc_total = 0.0
    spot_usdc_available = 0.0
    if spot_state is None:
        spot_state = _cached_spot(force=force_spot)
    if isinstance(spot_state, dict):
        for bal in spot_state.get("balances", []):
            if isinstance(bal, dict) and str(bal.get("coin", "")).upper() == "USDC":
                total = float(bal.get("total", 0) or 0)
                hold = float(bal.get("hold", 0) or 0)
                spot_usdc_total = total
                spot_usdc_available = max(0.0, total - hold)
                break

    positions = state.get("assetPositions", []) if isinstance(state, dict) else []
    if perps_equity == 0 and spot_usdc_total > 0:
        unrealized_pnl = 0.0
        if isinstance(positions, list):
            unrealized_pnl = sum(
                float(item.get("position", {}).get("unrealizedPnl", 0) or 0)
                for item in positions
                if isinstance(item, dict)
            )
        equity = spot_usdc_total + unrealized_pnl
        available = max(0.0, spot_usdc_available - total_margin_used)
    else:
        equity = perps_equity + spot_usdc_total
        available = perps_withdrawable + spot_usdc_available

    return equity, available


def build_actual_pnl_report(fills=None) -> str:
    """Section 1: Real P&L from actual trades taken"""
    if fills is None:
        try:
            fills = config.info.user_fills(config.MAIN_ADDRESS)
        except Exception as exc:
            return f"📈 ACTUAL P&L (Real Trades)\nError fetching fills: {exc}"

    closed = [f for f in (fills or []) if isinstance(f, dict) and float(f.get("closedPnl", 0) or 0) != 0]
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
        try:
            ts = datetime.fromtimestamp(float(f.get("time", 0)) / 1000, config.UK_TZ).strftime("%m/%d %H:%M")
        except Exception:
            ts = "??/?? ??:??"
        lines.append(f"• {ts} {f['coin']} {f['side']} | Net: ${net:+.2f}")

    win_rate = (wins / len(closed) * 100) if closed else 0

    try:
        state = cached_user_state(force=True)
        equity, _ = get_account_balances(state, force_spot=True)
        deposited = equity - total_net
        pnl_pct = (total_net / deposited * 100) if deposited > 0 else 0.0
        pct_str = f" | {pnl_pct:+.2f}% on deposits"
    except Exception:
        pct_str = ""

    return (
        f"📈 ACTUAL P&L (Real Trades - Current Wallet)\n"
        f"Total Net PnL: ${total_net:+.2f}{pct_str} | Win Rate: {win_rate:.0f}%\n\n" +
        "\n".join(lines)
    )


def build_333_projection(fills=None) -> str:
    """Section 2: Projected P&L if every trade was taken at exactly $333"""
    if fills is None:
        try:
            fills = config.info.user_fills(config.MAIN_ADDRESS)
        except Exception as exc:
            return f"📊 $333 PER TRADE PROJECTION\nError: {exc}"

    closed = [f for f in (fills or []) if isinstance(f, dict) and float(f.get("closedPnl", 0) or 0) != 0]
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


def build_4week_projection(fills=None) -> str:
    """28-day run-rate from realized PnL minus every fill fee.

    Days of data are the span of userFills `time` (unix ms), with a 1-day
    floor. Entry fees are included here because this figure is an aggregate.
    build_actual_pnl_report and build_333_projection still attribute exit-leg
    fees on each closing fill: entry fees do not sit on that fill, and folding
    them into those per-close lines would need open/close matching.
    """
    if fills is None:
        try:
            fills = config.info.user_fills(config.MAIN_ADDRESS)
        except Exception as exc:
            return f"📅 4-WEEK PROJECTION\nError: {exc}"
    return _format_4week_projection(fills)


def build_1000_weighting(fills=None) -> str:
    """Section 3: Recommended allocation weights for $1000 per trade"""
    if fills is None:
        try:
            fills = config.info.user_fills(config.MAIN_ADDRESS)
        except Exception:
            return "💡 $1000 ALLOCATION RECOMMENDATION\nUnable to fetch history."

    closed = [f for f in (fills or []) if isinstance(f, dict) and float(f.get("closedPnl", 0) or 0) != 0]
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


def _projection_fetch_error(exc: Exception) -> str:
    return (
        f"📈 ACTUAL P&L (Real Trades)\nError fetching fills: {exc}\n\n"
        f"📊 $333 PER TRADE PROJECTION\nError: {exc}\n\n"
        f"💡 $1000 ALLOCATION RECOMMENDATION\nUnable to fetch history.\n\n"
        f"📅 4-WEEK PROJECTION\nError: {exc}"
    )


def _render_scaling(fills) -> str:
    actual = build_actual_pnl_report(fills)
    proj333 = build_333_projection(fills)
    weight = build_1000_weighting(fills)
    four_week = build_4week_projection(fills)
    return f"{actual}\n\n{proj333}\n\n{weight}\n\n{four_week}"


def build_scaling_projection(
    current_equity: float = 0.0,
    target_bankroll: float = 1000.0,
    fills=None,
    *,
    force: bool = False,
) -> str:
    """Returns all three sections cleanly + new 4-week projection.

    Fills are fetched once and passed into every section. A caller that already
    holds the snapshot can pass `fills` so this does not hit Hyperliquid again.
    """
    del current_equity, target_bankroll
    if fills is None:
        try:
            fills = cached_user_fills(force=force)
        except Exception as exc:
            return _projection_fetch_error(exc)
    return _render_scaling(fills)


def _position_text(state: dict) -> str:
    pos_lines = []
    positions = state.get("assetPositions", []) if isinstance(state, dict) else []
    if isinstance(positions, list):
        for item in positions:
            if not isinstance(item, dict):
                continue
            pos = item.get("position", {})
            if not isinstance(pos, dict):
                continue
            szi = float(pos.get("szi", 0) or 0)
            if szi != 0:
                side = "LONG" if szi > 0 else "SHORT"
                pos_lines.append(
                    f"• {pos.get('coin')} {side}: {abs(szi)} @ ${float(pos.get('entryPx', 0) or 0)} "
                    f"(uPnL: ${float(pos.get('unrealizedPnl', 0) or 0):+.2f})"
                )
    return "\n".join(pos_lines) if pos_lines else "• No open positions"


def _expiry_line() -> str:
    days_left = get_days_until_expiry()
    expiry_line = f"{days_left} days left ({config.API_EXPIRY_STR})" if days_left >= 0 else "Unknown"
    if 0 <= days_left <= 7:
        expiry_line += " ⚠️ RENEW SOON!"
    return expiry_line


def _common_status_bits(state, fills):
    equity, withdrawable = get_account_balances(state)
    mode = "⏸ PAUSED" if config.BOT_PAUSED else "🟢 ACTIVE"
    net = "Testnet" if config.USE_TESTNET else "Mainnet"
    size_txt = f"${config.OVERRIDE_USD_AMOUNT:.2f} (Telegram override)" if config.OVERRIDE_USD_AMOUNT else "TradingView JSON default"
    blocked_txt = ", ".join(sorted(config.BLOCKED_COINS)) if config.BLOCKED_COINS else "None"
    lev_txt = format_leverage_summary()
    detected_txt = ", ".join(get_live_alert_coins(state=state, fills=fills if fills is not None else [])) or "None detected yet"
    return {
        "equity": equity,
        "withdrawable": withdrawable,
        "mode": mode,
        "net": net,
        "size_txt": size_txt,
        "blocked_txt": blocked_txt,
        "lev_txt": lev_txt,
        "detected_txt": detected_txt,
        "pos_text": _position_text(state),
        "expiry_line": _expiry_line(),
    }


def _load_status_inputs(force: bool = False):
    state = cached_user_state(force=force)
    try:
        fills = cached_user_fills(force=force)
    except Exception as exc:
        print("Fills fetch error:", repr(exc))
        fills = None
    return state, fills


def build_compact_status(title: str = "📊 BOT STATUS REPORT", force: bool = False) -> str:
    """Short Status / daily card. The four projection sections are separate."""
    state, fills = _load_status_inputs(force=force)
    bits = _common_status_bits(state, [] if fills is None else fills)
    return (
        f"{title}\n"
        f"State: {bits['mode']} ({bits['net']})\n"
        f"Account Equity: ${bits['equity']:.2f}\n"
        f"Available Margin: ${bits['withdrawable']:.2f}\n"
        f"Trade Size: {bits['size_txt']}\n"
        f"Leverage: {bits['lev_txt']}\n"
        f"Paused Coins: {bits['blocked_txt']}\n"
        f"Live Alert Tickers: {bits['detected_txt']}\n\n"
        f"Open Positions:\n{bits['pos_text']}\n\n"
        f"🔑 API Key Expiry: {bits['expiry_line']}\n"
        f"📅 Tap Projections for the P&L sections."
    )


def build_status_report(title: str = "📊 BOT STATUS REPORT") -> str:
    state, fills = _load_status_inputs(force=False)
    if fills is None:
        scaling_section = build_scaling_projection()
        fills_for_coins = []
    else:
        scaling_section = build_scaling_projection(fills=fills)
        fills_for_coins = fills
    bits = _common_status_bits(state, fills_for_coins)

    return (
        f"{title}\nState: {bits['mode']} ({bits['net']})\nTrade Size: {bits['size_txt']}\n"
        f"Live Alert Tickers: {bits['detected_txt']}\n"
        f"Leverage Overrides: {bits['lev_txt']}\n"
        f"Paused Coins: {bits['blocked_txt']}\n"
        f"Account Equity: ${bits['equity']:.2f}\nAvailable Margin: ${bits['withdrawable']:.2f}\n\n"
        f"Open Positions:\n{bits['pos_text']}\n\n"
        f"{scaling_section}\n\n"
        f"🔑 API Key Expiry: {bits['expiry_line']}"
    )


def build_history_report(force: bool = False) -> str:
    fills = cached_user_fills(force=force)
    if not fills:
        return "📈 RECENT TRADE HISTORY\nNo completed fills found yet."

    closed_fills = [f for f in fills if isinstance(f, dict) and float(f.get("closedPnl", 0) or 0) != 0][:20]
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

        try:
            ts = datetime.fromtimestamp(float(f.get("time", 0)) / 1000, config.UK_TZ).strftime("%m/%d %H:%M")
        except Exception:
            ts = "??/?? ??:??"

        lines.append(
            f"• {ts} {f.get('coin')} {side} {sz} @ ${px} | Net PnL: ${net:+.2f} ({pct:+.1f}%)"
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
        fills = cached_user_fills()
    except Exception as exc:
        return f"📅 WEEKLY P&L REPORT\nError fetching fills: {exc}"

    closed = [f for f in fills if isinstance(f, dict) and float(f.get("closedPnl", 0) or 0) != 0]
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


async def _fetch_feed(client, source_name: str, feed_url: str):
    try:
        resp = await client.get(feed_url, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            return source_name, None
        return source_name, resp.text
    except Exception as exc:
        print(f"News feed error ({source_name}):", repr(exc))
        return source_name, None


def _collect_headlines(source_name: str, xml_text: str, seen_titles: set, dynamic_kw, priority_items: list, general_items: list) -> None:
    root = ET.fromstring(xml_text)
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


async def build_news_report() -> str:
    global _news_cache
    now = time.monotonic()
    if _news_cache and now - _news_cache[0] < NEWS_CACHE_TTL:
        return _news_cache[1]

    try:
        coins = await call_hl(get_live_alert_coins)
    except Exception as exc:
        print("News coin lookup error:", repr(exc))
        coins = list(getattr(config, "INITIAL_COINS", []) or [])

    dynamic_kw = tuple(str(c).lower() for c in coins) + WATCH_KEYWORDS
    priority_items: list[str] = []
    general_items: list[str] = []
    seen_titles: set[str] = set()

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        fetched = await asyncio.gather(*[_fetch_feed(client, name, url) for name, url in NEWS_FEEDS])

    for source_name, xml_text in fetched:
        if not xml_text:
            continue
        try:
            _collect_headlines(source_name, xml_text, seen_titles, dynamic_kw, priority_items, general_items)
        except Exception as exc:
            print(f"News feed error ({source_name}):", repr(exc))

    selected = (priority_items + general_items)[:8]
    if not selected:
        return "📰 CRYPTO NEWS DIGEST\nUnable to fetch headlines right now. Try again shortly."

    coins_label = ", ".join(coins) or "LINK, BNB, ZEC"
    text = (
        "📰 CRYPTO NEWS DIGEST\n"
        f"(Prioritising {coins_label} & Major Market Movers)\n\n"
        + "\n".join(selected)
    )
    _news_cache = (now, text)
    return text


def _coin_net(fills, state) -> dict[str, float]:
    coin_net: dict[str, float] = {}
    for fill in fills:
        if not isinstance(fill, dict):
            continue
        coin = fill.get("coin")
        if not coin or coin in config.BLOCKED_COINS:
            continue
        net = float(fill.get("closedPnl", 0) or 0) - float(fill.get("fee", 0) or 0)
        coin_net[coin] = coin_net.get(coin, 0.0) + net

    positions = state.get("assetPositions", []) if isinstance(state, dict) else []
    if isinstance(positions, list):
        for item in positions:
            if not isinstance(item, dict):
                continue
            pos = item.get("position", {})
            if not isinstance(pos, dict):
                continue
            coin = pos.get("coin")
            if coin and coin not in config.BLOCKED_COINS and float(pos.get("szi", 0) or 0) != 0:
                coin_net[coin] = coin_net.get(coin, 0.0) + float(pos.get("unrealizedPnl", 0) or 0)
    return coin_net


async def pause_underperforming_coin() -> str:
    fills = await call_hl(lambda: list(config.info.user_fills(config.MAIN_ADDRESS) or [])[:40])
    state = await call_hl(config.info.user_state, config.MAIN_ADDRESS)
    coin_net = _coin_net(fills, state)

    if not coin_net:
        return "ℹ️ No active unblocked coins found to evaluate."

    worst_coin = min(coin_net, key=coin_net.get)
    worst_val = coin_net[worst_coin]
    if worst_val >= 0:
        return (
            "ℹ️ No underperforming coin qualifies. "
            f"The weakest is {worst_coin} at ${worst_val:+.2f}, which is not negative, so nothing was paused."
        )

    async with _hold_coin_locks([worst_coin]):
        config.BLOCKED_COINS.add(worst_coin)
        _persist_state()
    return (
        f"⏸ PAUSED UNDERPERFORMING COIN: {worst_coin}\n"
        f"Recent Net Performance (Realised + uPnL - Fees): ${worst_val:+.2f}\n"
        f"Blocked Coins: {', '.join(sorted(config.BLOCKED_COINS))}\n"
        f"Profitable coins will continue trading normally. Use /unblock {worst_coin} to re-enable."
    )


async def close_worst_position() -> str:
    try:
        state = await call_hl(config.info.user_state, config.MAIN_ADDRESS)
        losers = []
        for item in state.get("assetPositions", []):
            pos = item.get("position", {})
            szi = float(pos.get("szi", 0) or 0)
            upnl = float(pos.get("unrealizedPnl", 0) or 0)
            if szi != 0 and upnl < 0:
                losers.append((upnl, pos["coin"]))
        if not losers:
            return "✅ No losing positions open right now. Winning positions left untouched."
        losers.sort(key=lambda x: x[0])
        worst_pnl, worst_coin = losers[0]
        async with _hold_coin_locks([worst_coin]):
            await call_hl(cancel_open_orders_for_coin, worst_coin)
            result = await call_hl(config.exchange.market_close, worst_coin)
        err = hl_action_error(result) if isinstance(result, dict) else ("no position was closed" if result is None else None)
        clear_account_cache()
        if err:
            return f"❌ Failed to close worst position {worst_coin}: {err}"
        return f"🚨 Closed worst losing position: {worst_coin} (uPnL: ${worst_pnl:+.2f}).\nAll other positions left open."
    except Exception as exc:
        return f"❌ Error closing worst position: {str(exc)}"


async def close_all_positions() -> str:
    try:
        preview_orders = await call_hl(config.info.open_orders, config.MAIN_ADDRESS)
        preview_state = await call_hl(config.info.user_state, config.MAIN_ADDRESS)
        coins = [order.get("coin") for order in preview_orders if isinstance(order, dict)]
        for item in preview_state.get("assetPositions", []):
            pos = item.get("position", {}) if isinstance(item, dict) else {}
            if isinstance(pos, dict):
                coins.append(pos.get("coin"))
        coins.extend(getattr(config, "ACTIVE_ALERT_COINS", {}) or {})

        async with _hold_coin_locks(coins):
            for order in await call_hl(config.info.open_orders, config.MAIN_ADDRESS):
                await call_hl(config.exchange.cancel, order["coin"], order["oid"])
            closed = []
            failed = []
            state = await call_hl(config.info.user_state, config.MAIN_ADDRESS)
            for item in state.get("assetPositions", []):
                pos = item.get("position", {})
                if float(pos.get("szi", 0) or 0) == 0:
                    continue
                coin = pos["coin"]
                result = await call_hl(config.exchange.market_close, coin)
                err = hl_action_error(result) if isinstance(result, dict) else ("no position was closed" if result is None else None)
                if err:
                    failed.append(f"{coin} ({err})")
                else:
                    closed.append(coin)
        clear_account_cache()
        if failed and closed:
            return (
                "🚨 Emergency Close-All executed!\n"
                f"Closed: {', '.join(closed)}\n"
                f"Failed: {', '.join(failed)}"
            )
        if failed:
            return "❌ Close-All had failures:\n" + "\n".join(failed)
        if closed:
            return f"🚨 Emergency Close-All executed!\nClosed: {', '.join(closed)}"
        return "🚨 No open positions found (all open orders cleared)."
    except Exception as exc:
        return f"❌ Error during Close-All: {str(exc)}"


async def execute_trade_task(data: dict, notify_fn):
    try:
        coin = str(data["coin"]).upper()
    except Exception as exc:
        await notify_fn(f"❌ Trade error for {data.get('coin')}: {exc}")
        return

    async with lock_for_coin(coin):
        try:
            await _execute_locked_trade(data, notify_fn, coin)
        except Exception as exc:
            await notify_fn(f"❌ Trade error for {coin}: {exc}")
        finally:
            clear_account_cache()


async def _execute_locked_trade(data: dict, notify_fn, coin: str):
    config.ACTIVE_ALERT_COINS[coin] = time.time()
    position = str(data["position"]).lower()
    usd_amount = config.OVERRIDE_USD_AMOUNT if config.OVERRIDE_USD_AMOUNT is not None else float(data["usd_amount"])
    tp_percent = float(data.get("tp_percent", 0) or 0)
    sl_percent = float(data.get("sl_percent", 0) or 0)

    if position == "flat":
        await call_hl(cancel_open_orders_for_coin, coin)
        result = await call_hl(config.exchange.market_close, coin)
        if result is None:
            await notify_fn(f"ℹ️ {coin} had no open position. Open orders were cleared.")
            return
        err = hl_action_error(result)
        if err or not isinstance(result, dict) or str(result.get("status", "")).lower() not in {"ok", ""}:
            detail = err or "the close was not accepted"
            await notify_fn(f"❌ Failed to close {coin}: {detail}")
            return
        await notify_fn(f"✅ CLOSED {coin} and cleared open orders.")
        return

    if config.BOT_PAUSED:
        await notify_fn(f"⏸ Ignored {position.upper()} {coin} entry because bot is PAUSED.")
        return

    if coin in config.BLOCKED_COINS:
        await notify_fn(
            f"⏸ Ignored {position.upper()} {coin} entry because {coin} is in BLOCKED_COINS. "
            f"Send /unblock {coin} to re-enable."
        )
        return

    await call_hl(cancel_open_orders_for_coin, coin)
    flat = await call_hl(config.exchange.market_close, coin)
    if isinstance(flat, dict):
        flat_err = hl_action_error(flat)
        if flat_err:
            await notify_fn(f"❌ Could not flatten the existing {coin} position before the new entry: {flat_err}")
            return

    lev_note = "Default"
    if coin in config.LEVERAGE_SETTINGS:
        target_lev = config.LEVERAGE_SETTINGS[coin]
        lev_res = await call_hl(config.exchange.update_leverage, target_lev, coin, is_cross=True)
        ok, detail = leverage_accepted(lev_res)
        if not ok:
            await notify_fn(f"❌ {coin} entry skipped. Leverage {target_lev}x was not accepted: {detail}")
            return
        lev_note = f"{target_lev}x (Cross)"

    live_price = float((await call_hl(config.info.all_mids))[coin])
    decimals = await call_hl(get_coin_decimals, coin)
    size = round(usd_amount / live_price, decimals)
    if size * live_price < 10.2:
        size = round(10.5 / live_price, decimals)

    is_buy = position == "long"
    result = await call_hl(config.exchange.market_open, coin, is_buy, size, None, 0.01)
    err = hl_action_error(result)
    opened, entry_price = filled_avg_px(result, live_price)
    if err or not opened:
        await notify_fn(f"❌ {position.upper()} {coin} entry failed: {err or 'order was not filled'}")
        return

    tp_text, sl_text = "None", "None"
    tp_failed = False
    sl_failed = False
    if tp_percent > 0:
        raw_tp = entry_price * (1 + tp_percent / 100) if is_buy else entry_price * (1 - tp_percent / 100)
        tp_trig = round_hl_price(raw_tp, decimals)
        tp_lim = round_hl_price(tp_trig * (0.95 if is_buy else 1.05), decimals)
        tp_res = await call_hl(
            config.exchange.order,
            coin,
            not is_buy,
            size,
            tp_lim,
            {"trigger": {"triggerPx": tp_trig, "isMarket": True, "tpsl": "tp"}},
            reduce_only=True,
        )
        tp_text = describe_trigger_order(tp_res, tp_trig, f"TP (+{tp_percent}%)")
        tp_failed = bool(hl_action_error(tp_res)) or not isinstance(tp_res, dict)

    if sl_percent > 0:
        raw_sl = entry_price * (1 - sl_percent / 100) if is_buy else entry_price * (1 + sl_percent / 100)
        sl_trig = round_hl_price(raw_sl, decimals)
        sl_lim = round_hl_price(sl_trig * (1.05 if is_buy else 0.95), decimals)
        sl_res = await call_hl(
            config.exchange.order,
            coin,
            not is_buy,
            size,
            sl_lim,
            {"trigger": {"triggerPx": sl_trig, "isMarket": True, "tpsl": "sl"}},
            reduce_only=True,
        )
        sl_text = describe_trigger_order(sl_res, sl_trig, f"SL (-{sl_percent}%)")
        sl_failed = bool(hl_action_error(sl_res)) or not isinstance(sl_res, dict)

    if tp_failed or sl_failed:
        head = f"⚠️ {position.upper()} {coin} opened @ ~${entry_price}, but a TP/SL order failed"
    else:
        head = f"✅ {position.upper()} {coin} @ ~${entry_price}"
    await notify_fn(
        f"{head}\n"
        f"Size: {size} | Leverage: {lev_note}\n"
        f"TP: {tp_text}\n"
        f"SL: {sl_text}"
    )
