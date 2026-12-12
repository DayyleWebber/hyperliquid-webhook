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
        [{"text": "🔄 Refresh", "callback_data": "status_refresh"}],
        [{"text": "📈 History", "callback_data": "status_history"}],
    ]
}


async def send_telegram(text: str, reply_markup=None):
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        print("Telegram not configured — skipping send")
        return
    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": config.TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(url, json=payload)
    except Exception as e:
        print("Telegram send error:", repr(e))


async def telegram_polling_loop():
    # Placeholder – real implementation lives in the full file
    while True:
        await asyncio.sleep(3600)