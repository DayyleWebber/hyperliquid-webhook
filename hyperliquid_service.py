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
    if fills is None:
        try:
            fills = config.info.user_fills(config.MAIN_ADDRESS)
        except Exception as exc:
            return f"📅 4-WEEK PROJECTION\nError: {exc}"
    return _format_4week_projection(fills)