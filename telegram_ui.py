import json
import time
import asyncio
from datetime import datetime
import httpx
import config
from hyperliquid_service import (
    get_live_alert_coins,
    format_leverage_summary,
    build_status_report,
    build_history_report,
    build_news_report,
    pause_underperforming_coin,
    close_worst_position,
    close_all_positions,
)
from grok_supervisor import (
    run_grok_chat_turn,
    push_proposed_file_to_github_pr,
    run_grok_audit,
    deep_dive_render_logs,
    optimise_trade_sizes,
    grok_market_risk_check,
    run_fleet_health_check,
    create_grok_pull_request,
)

MAIN_MENU = {
    "keyboard": [
        [{"text": "📊 Status"}, {"text": "📈 History"}],
        [{"text": "⏸ Pause"}, {"text": "▶️ Resume"}],
        [{"text": "📅 Report"}, {"text": "📰 News"}],
        [{"text": "⚙️ Leverage"}, {"text": "🧠 Grok Audit"}],
        [{"text": "🤖 Fleet Health Check"}, {"text": "💬 Ask Grok AI"}],
        [{"text": "📉 Charts"}, {"text": "🚨 Close All"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

AUDIT_INLINE_KB = {
    "inline_keyboard": [
        [{"text": "🛠️ Build GitHub PR From This Audit", "callback_data": "audit_build_pr"}],
        [
            {"text": "⏸ Pause Underperforming Coin", "callback_data": "audit_pause_worst"},
            {"text": "📏 Optimise Trade Sizes", "callback_data": "audit_optimise_sizes"},
        ],
        [
            {"text": "🔍 Deep-Dive Render Logs", "callback_data": "audit_render_logs"},
            {"text": "💬 Ask Grok AI", "callback_data": "grok_chat_start"},
        ],
    ]
}

NEWS_INLINE_KB = {
    "inline_keyboard": [
        [
            {"text": "🧠 Grok Market Risk Check", "callback_data": "news_risk_check"},
            {"text": "💬 Ask Grok AI", "callback_data": "grok_chat_start"},
        ]
    ]
}

STATUS_INLINE_KB = {
    "inline_keyboard": [
        [
            {"text": "🔄 Refresh Status", "callback_data": "status_refresh"},
            {"text": "🚨 Close Worst Position", "callback_data": "status_close_worst"},
        ],
        [{"text": "💬 Ask Grok AI", "callback_data": "grok_chat_start"}],
    ]
}

GROK_CHAT_INLINE_KB = {
    "inline_keyboard": [
        [
            {"text": "🧹 Clear Memory", "callback_data": "grok_chat_clear"},
            {"text": "❌ Exit Grok Chat", "callback_data": "grok_chat_exit"},
        ]
    ]
}

GROK_CHAT_PR_INLINE_KB = {
    "inline_keyboard": [
        [{"text": "🚀 Push Directly to GitHub PR", "callback_data": "grok_push_pr"}],
        [
            {"text": "🧹 Clear Memory", "callback_data": "grok_chat_clear"},
            {"text": "❌ Exit Grok Chat", "callback_data": "grok_chat_exit"},
        ],
    ]
}

CHART_INLINE_KB = {
    "inline_keyboard": [
        [{"text": "🔄 Refresh Charts", "callback_data": "chart_refresh"}],
        [{"text": "💬 Ask Grok AI", "callback_data": "grok_chat_start"}],
    ]
}


def build_leverage_coin_kb() -> dict:
    """Dynamically builds inline coin buttons strictly from live alert tickers."""
    coins = get_live_alert_coins()
    rows = []
    for i in range(0, len(coins), 3):
        chunk = coins[i:i + 3]
        rows.append([
            {
                "text": f"{c} ({config.LEVERAGE_SETTINGS[c]}x)" if c in config.LEVERAGE_SETTINGS else c,
                "callback_data": f"lev_coin_{c}",
            }
            for c in chunk
        ])
    rows.append([{"text": "🔄 Refresh Coins", "callback_data": "lev_back"}])
    return {"inline_keyboard": rows}


def build_leverage_value_kb(coin: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "2x", "callback_data": f"lev_set_{coin}_2"},
                {"text": "3x", "callback_data": f"lev_set_{coin}_3"},
                {"text": "5x", "callback_data": f"lev_set_{coin}_5"},
                {"text": "10x", "callback_data": f"lev_set_{coin}_10"},
                {"text": "20x", "callback_data": f"lev_set_{coin}_20"},
            ],
            [
                {"text": "🧹 Clear", "callback_data": f"lev_clear_{coin}"},
                {"text": "⬅️ Back", "callback_data": "lev_back"},
            ],
        ]
    }


def normalize_cmd_text(text: str) -> str:
    """Strips invisible Unicode variation selectors (e.g. U+FE0F on ⚙️) and normalises whitespace."""
    cleaned = text.replace("\ufe0f", "").replace("\ufe0e", "")
    return " ".join(cleaned.strip().lower().split())


def tg_url(method: str) -> str:
    return f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/{method}"


def _generate_sparkline(values: list[float]) -> str:
    if not values:
        return "▁▁▁▁▁"
    min_v, max_v = min(values), max(values)
    if max_v == min_v:
        return "▃▃▃▃▃"
    bars = "▁▂▃▄▅▆▇█"
    return "".join(bars[int((v - min_v) / (max_v - min_v) * (len(bars) - 1))] for v in values)


def _generate_mini_bars(values: list[float]) -> str:
    if not values:
        return ""
    min_v, max_v = min(values), max(values)
    if max_v == min_v:
        return "|||||"
    bars = "▁▂▃▄▅▆▇█"
    return " ".join(bars[int((v - min_v) / (max_v - min_v) * (len(bars) - 1))] for v in values)


async def build_lightweight_charts() -> str:
    coins = get_live_alert_coins()
    if not coins:
        return "📉 No active alert coins detected yet."

    lines = ["📉 LIGHTWEIGHT CHARTS (relative to alerts)"]
    fills = config.info.user_fills(config.MAIN_ADDRESS)[:60]

    for coin in coins[:6]:
        coin_fills = [f for f in fills if f.get("coin") == coin]
        if not coin_fills:
            continue

        prices = [float(f["px"]) for f in coin_fills[:8]]
        if len(prices) < 3:
            continue

        spark = _generate_sparkline(prices)
        bars = _generate_mini_bars(prices)
        change = ((prices[0] - prices[-1]) / prices[-1] * 100) if prices[-1] else 0
        ts = datetime.fromtimestamp(config.ACTIVE_ALERT_COINS.get(coin, time.time())).strftime("%H:%M")

        lines.append(
            f"{coin} • alerted ~{ts} UTC\n"
            f"  {spark}  {bars}\n"
            f"  Δ {change:+.2f}% | last ${prices[0]:.4f}"
        )

    return "\n\n".join(lines) if len(lines) > 1 else "📉 Not enough recent data for charts yet."


async def send_telegram(message: str, reply_markup: dict | None = None):
    if message == "__TYPING__":
        await send_typing_action()
        return
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    chunks = [message[i:i + 3900] for i in range(0, len(message), 3900)] or [message]
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            for idx, chunk in enumerate(chunks):
                payload = {"chat_id": config.TELEGRAM_CHAT_ID, "text": chunk}
                if idx == len(chunks) - 1:
                    payload["reply_markup"] = reply_markup if reply_markup is not None else MAIN_MENU
                await client.post(tg_url("sendMessage"), json=payload)
    except Exception as e:
        print("Telegram send error:", repr(e))


async def send_telegram_document(filename: str, content: str, caption: str = "", reply_markup: dict | None = None):
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            files = {"document": (filename, content.encode("utf-8"), "text/plain")}
            data = {"chat_id": config.TELEGRAM_CHAT_ID, "caption": caption[:1000]}
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            await client.post(tg_url("sendDocument"), data=data, files=files)
    except Exception as e:
        print("Telegram sendDocument error:", repr(e))


async def edit_telegram_message(message_id: int, text: str, reply_markup: dict | None = None):
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            payload = {
                "chat_id": config.TELEGRAM_CHAT_ID,
                "message_id": message_id,
                "text": text[:4000],
            }
            if reply_markup:
                payload["reply_markup"] = reply_markup
            await client.post(tg_url("editMessageText"), json=payload)
    except Exception as e:
        print("Telegram edit error:", repr(e))


async def answer_callback(callback_id: str, text: str = ""):
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            payload = {"callback_query_id": callback_id}
            if text:
                payload["text"] = text
            await client.post(tg_url("answerCallbackQuery"), json=payload)
    except Exception as e:
        print("Callback answer error:", repr(e))


async def handle_inline_callback(cb: dict):
    cb_id = cb["id"]
    data = cb.get("data", "")
    msg = cb.get("message", {})
    message_id = msg.get("message_id")

    await answer_callback(cb_id)

    if data.startswith("lev_coin_"):
        coin = data.replace("lev_coin_", "")
        current = f"{config.LEVERAGE_SETTINGS[coin]}x" if coin in config.LEVERAGE_SETTINGS else "Exchange Default"
        if message_id:
            await edit_telegram_message(
                message_id,
                f"⚙️ {coin} LEVERAGE\nCurrent: {current}\n\nSelect leverage for {coin}:",
                reply_markup=build_leverage_value_kb(coin),
            )
    elif data.startswith("lev_set_"):
        parts = data.split("_")
        coin, lev = parts[2], int(parts[3])
        config.LEVERAGE_SETTINGS[coin] = lev
        try:
            config.exchange.update_leverage(lev, coin, is_cross=True)
            sync_note = "Applied immediately on exchange."
        except Exception as e:
            sync_note = f"Exchange sync failed: {e}"
        if message_id:
            await edit_telegram_message(
                message_id,
                f"✅ {coin} leverage set to {lev}x\n{sync_note}",
                reply_markup=build_leverage_coin_kb(),
            )
    elif data == "lev_back":
        if message_id:
            await edit_telegram_message(
                message_id,
                "⚙️ LEVERAGE SETTINGS\nSelect coin:",
                reply_markup=build_leverage_coin_kb(),
            )
    elif data == "lev_clear_":
        coin = data.replace("lev_clear_", "")
        config.LEVERAGE_SETTINGS.pop(coin, None)
        if message_id:
            await edit_telegram_message(
                message_id,
                f"🧹 Cleared leverage override for {coin}",
                reply_markup=build_leverage_coin_kb(),
            )
    elif data == "chart_refresh":
        charts = await build_lightweight_charts()
        if message_id:
            await edit_telegram_message(message_id, charts, reply_markup=CHART_INLINE_KB)
    elif data == "status_refresh":
        report = build_status_report("📊 BOT STATUS REPORT")
        if message_id:
            await edit_telegram_message(message_id, report, reply_markup=STATUS_INLINE_KB)
    elif data == "status_close_worst":
        result = await close_worst_position()
        await send_telegram(result)
    # ... (rest of existing callback handlers remain unchanged)


async def send_typing_action():
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(tg_url("sendChatAction"), json={"chat_id": config.TELEGRAM_CHAT_ID, "action": "typing"})
    except Exception:
        pass