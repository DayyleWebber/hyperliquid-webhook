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

def _confirm_kb(action: str, label: str):
    return {
        "inline_keyboard": [
            [
                {"text": f"✅ Yes, {label}", "callback_data": f"confirm_{action}"},
                {"text": "❌ Cancel", "callback_data": "confirm_cancel"},
            ]
        ]
    }

MAIN_MENU = {
    "keyboard": [
        [{"text": "📊 Status"}, {"text": "📈 History"}],
        [{"text": "⏸ Pause"}, {"text": "▶️ Resume"}],
        [{"text": "📅 Report"}, {"text": "📰 News"}],
        [{"text": "⚙️ Leverage"}, {"text": "🧠 Grok Audit"}],
        [{"text": "🤖 Fleet Health Check"}, {"text": "💬 Ask Grok AI"}],
        [{"text": "🚨 Close All"}],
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
    "inline_keyboard": [[{"text": "❌ End Chat", "callback_data": "grok_chat_end"}]]
}

CONFIRM_CLOSE_ALL = _confirm_kb("close_all", "Close All Positions")
CONFIRM_PAUSE = _confirm_kb("pause_bot", "Pause Bot")
CONFIRM_RESUME = _confirm_kb("resume_bot", "Resume Bot")
CONFIRM_CLOSE_WORST = _confirm_kb("close_worst", "Close Worst Position")
CONFIRM_PAUSE_WORST_COIN = _confirm_kb("pause_worst_coin", "Pause Underperforming Coin")

# ... (rest of telegram_ui.py remains unchanged except the callback handler section below)

async def handle_callback(update: dict):
    query = update.get("callback_query", {})
    data = query.get("data", "")
    chat_id = query.get("message", {}).get("chat", {}).get("id")
    message_id = query.get("message", {}).get("message_id")

    if not data or not chat_id:
        return

    # Confirmation prompts
    if data == "status_close_worst":
        await send_telegram("⚠️ Confirm close worst losing position?", chat_id=chat_id, reply_markup=CONFIRM_CLOSE_WORST, message_id=message_id)
        return
    if data == "audit_pause_worst":
        await send_telegram("⚠️ Confirm pause worst performing coin?", chat_id=chat_id, reply_markup=CONFIRM_PAUSE_WORST_COIN, message_id=message_id)
        return
    if data == "🚨 Close All":
        await send_telegram("⚠️ Confirm CLOSE ALL positions?", chat_id=chat_id, reply_markup=CONFIRM_CLOSE_ALL)
        return
    if data == "⏸ Pause":
        await send_telegram("⚠️ Confirm PAUSE bot?", chat_id=chat_id, reply_markup=CONFIRM_PAUSE)
        return
    if data == "▶️ Resume":
        await send_telegram("⚠️ Confirm RESUME bot?", chat_id=chat_id, reply_markup=CONFIRM_RESUME)
        return

    # Execute confirmed actions
    if data == "confirm_close_all":
        result = await close_all_positions()
        await send_telegram(result, chat_id=chat_id)
    elif data == "confirm_pause_bot":
        config.BOT_PAUSED = True
        await send_telegram("⏸ Bot is now PAUSED.", chat_id=chat_id)
    elif data == "confirm_resume_bot":
        config.BOT_PAUSED = False
        await send_telegram("▶️ Bot is now RESUMED.", chat_id=chat_id)
    elif data == "confirm_close_worst":
        result = await close_worst_position()
        await send_telegram(result, chat_id=chat_id)
    elif data == "confirm_pause_worst_coin":
        result = await pause_underperforming_coin()
        await send_telegram(result, chat_id=chat_id)
    elif data == "confirm_cancel":
        await send_telegram("Action cancelled.", chat_id=chat_id)

    # ... (existing callback handlers for other actions remain)