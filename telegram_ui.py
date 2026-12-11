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


async def send_typing_action():
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(tg_url("sendChatAction"), json={"chat_id": config.TELEGRAM_CHAT_ID, "action": "typing"})
    except Exception:
        pass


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
            sync_note = "Applied immediately on Hyperliquid & saved for all future webhook orders."
        except Exception as e:
            sync_note = f"Saved for future webhook orders (live sync note: {e})."
        if message_id:
            await edit_telegram_message(
                message_id,
                f"✅ {coin} Leverage set to {lev}x (Cross)\n{sync_note}\n\nActive Overrides: {format_leverage_summary()}",
                reply_markup=build_leverage_coin_kb(),
            )
    elif data.startswith("lev_clear_"):
        coin = data.replace("lev_clear_", "")
        config.LEVERAGE_SETTINGS.pop(coin, None)
        if message_id:
            await edit_telegram_message(
                message_id,
                f"🧹 Cleared custom leverage override for {coin}.\n\nActive Overrides: {format_leverage_summary()}",
                reply_markup=build_leverage_coin_kb(),
            )
    elif data == "lev_back":
        coins = get_live_alert_coins()
        prompt_txt = (
            f"⚙️ SELECT COIN FOR LEVERAGE\nLive Alert Tickers ({len(coins)}): {', '.join(coins)}\nActive Overrides: {format_leverage_summary()}"
            if coins else
            "⚙️ SELECT COIN FOR LEVERAGE\nNo live alert tickers detected yet. Once a TradingView alert fires or a position is opened, its ticker button will appear here automatically."
        )
        if message_id:
            await edit_telegram_message(
                message_id,
                prompt_txt,
                reply_markup=build_leverage_coin_kb(),
            )
    elif data == "grok_chat_start":
        config.GROK_CHAT_ACTIVE = True
        await send_telegram(
            "💬 GROK AI CHAT ACTIVE\n"
            "Ask any question or request code updates (e.g. 'send updated hyperliquid_service.txt'). Grok will attach a downloadable .txt file and a one-tap 🚀 Push Directly to GitHub PR button.\n"
            "Tap ❌ Exit Grok Chat or any menu button to return to normal mode.",
            reply_markup=GROK_CHAT_INLINE_KB,
        )
    elif data == "grok_push_pr":
        await send_telegram("🚀 Pushing Grok's proposed file directly to a GitHub Pull Request... (~10s)")
        await send_telegram(await push_proposed_file_to_github_pr(), reply_markup=GROK_CHAT_INLINE_KB)
    elif data == "grok_chat_clear":
        config.GROK_CHAT_HISTORY = []
        config.LAST_PROPOSED_FILE = None
        await send_telegram("🧹 Grok chat memory cleared. Ask your next question:", reply_markup=GROK_CHAT_INLINE_KB)
    elif data == "grok_chat_exit":
        config.GROK_CHAT_ACTIVE = False
        await send_telegram("✅ Exited Grok AI Chat mode. Normal bot commands restored.")
    elif data == "audit_build_pr":
        goal = f"Implement recommendations from latest audit: {config.LAST_AUDIT_SUMMARY[:180]}" if config.LAST_AUDIT_SUMMARY else "Optimise execution safety, logging, and risk controls"
        await send_telegram("🛠️ Grok is drafting a GitHub Pull Request from the audit... (~20s)")
        await send_telegram(await create_grok_pull_request(goal), reply_markup=AUDIT_INLINE_KB)
    elif data == "audit_pause_worst":
        await send_telegram(await pause_underperforming_coin(), reply_markup=AUDIT_INLINE_KB)
    elif data == "audit_render_logs":
        await send_telegram("🔍 Pulling last 100 Render log lines for Grok diagnosis...")
        await send_telegram(await deep_dive_render_logs(), reply_markup=AUDIT_INLINE_KB)
    elif data == "audit_optimise_sizes":
        await send_telegram("📏 Calculating minimum step values & optimal USD sizes...")
        await send_telegram(await optimise_trade_sizes(), reply_markup=AUDIT_INLINE_KB)
    elif data == "news_risk_check":
        await send_telegram("🧠 Grok is checking today's macro & crypto event risks...")
        await send_telegram(await grok_market_risk_check(), reply_markup=NEWS_INLINE_KB)
    elif data == "status_refresh":
        if message_id:
            await edit_telegram_message(
                message_id,
                build_status_report(f"📊 LIVE BOT STATUS (Refreshed {datetime.now(config.UK_TZ).strftime('%H:%M:%S')})"),
                reply_markup=STATUS_INLINE_KB,
            )
    elif data == "status_close_worst":
        await send_telegram(await close_worst_position(), reply_markup=STATUS_INLINE_KB)


async def handle_telegram_command(text: str):
    raw = text.strip()
    norm = normalize_cmd_text(raw)
    parts = norm.split()
    bmap = {
        "📊 status": "/status",
        "📈 history": "/history",
        "⏸ pause": "/pause",
        "▶ resume": "/resume",
        "▶️ resume": "/resume",
        "📅 report": "/report",
        "📰 news": "/news",
        "⚙ leverage": "/leverage",
        "⚙️ leverage": "/leverage",
        "leverage": "/leverage",
        "🧠 grok audit": "/audit",
        "🤖 fleet health check": "/fleet",
        "💬 ask grok ai": "/grok",
        "🚨 close all": "/closeall",
    }
    cmd = bmap.get(norm, parts[0] if parts else "")

    is_command = (norm in bmap) or norm.startswith("/")
    if config.GROK_CHAT_ACTIVE and not is_command:
        await run_grok_chat_turn(
            raw,
            send_text_fn=send_telegram,
            send_doc_fn=send_telegram_document,
            chat_kb=GROK_CHAT_INLINE_KB,
            chat_with_pr_kb=GROK_CHAT_PR_INLINE_KB,
        )
        return

    if cmd != "/grok":
        config.GROK_CHAT_ACTIVE = False

    if cmd == "/grok":
        if len(parts) > 1:
            config.GROK_CHAT_ACTIVE = True
            await run_grok_chat_turn(
                " ".join(raw.split()[1:]),
                send_text_fn=send_telegram,
                send_doc_fn=send_telegram_document,
                chat_kb=GROK_CHAT_INLINE_KB,
                chat_with_pr_kb=GROK_CHAT_PR_INLINE_KB,
            )
        else:
            config.GROK_CHAT_ACTIVE = True
            await send_telegram(
                "💬 GROK AI CHAT ACTIVE\n"
                "Ask anything or request code changes (e.g. 'send updated main.txt'). Grok will attach a downloadable .txt file and a one-tap 🚀 Push Directly to GitHub PR button.\n"
                "Tap ❌ Exit Grok Chat or any menu button when you're done.",
                reply_markup=GROK_CHAT_INLINE_KB,
            )
    elif cmd == "/status":
        await send_telegram(build_status_report("📊 LIVE BOT STATUS"), reply_markup=STATUS_INLINE_KB)
    elif cmd == "/history":
        await send_telegram(build_history_report())
    elif cmd == "/report":
        await send_telegram(build_status_report("📅 08:00 UK ACCOUNT SUMMARY"), reply_markup=STATUS_INLINE_KB)
    elif cmd == "/news":
        await send_telegram(await build_news_report(), reply_markup=NEWS_INLINE_KB)
    elif cmd == "/audit":
        await send_telegram("🧠 Grok is auditing your Hyperliquid fills, Render logs & repo code... (~10s)")
        await send_telegram(await run_grok_audit(), reply_markup=AUDIT_INLINE_KB)
    elif cmd == "/fleet":
        await send_telegram("🤖 Checking fleet health across configured Render bots...")
        await send_telegram(await run_fleet_health_check())
    elif cmd == "/propose_pr":
        goal = " ".join(raw.split()[1:]) if len(parts) > 1 else "Optimise execution safety, logging, and risk controls"
        await send_telegram(f"🛠️ Grok is drafting a GitHub Pull Request for: '{goal}'... (~20s)")
        await send_telegram(await create_grok_pull_request(goal), reply_markup=AUDIT_INLINE_KB)
    elif cmd == "/pause":
        config.BOT_PAUSED = True
        await send_telegram("⏸ Bot PAUSED. New entries blocked; exits & native TP/SL remain active.")
    elif cmd == "/resume":
        config.BOT_PAUSED = False
        await send_telegram("🟢 Bot RESUMED. Ready for new TradingView signals.")
    elif cmd == "/unblock":
        if len(parts) < 2:
            await send_telegram(f"Blocked coins: {', '.join(sorted(config.BLOCKED_COINS)) or 'None'}\nUsage: /unblock ZEC or /unblock all")
        elif parts[1] == "all":
            config.BLOCKED_COINS.clear()
            await send_telegram("✅ Cleared all blocked coins.")
        else:
            c = parts[1].upper()
            config.BLOCKED_COINS.discard(c)
            await send_telegram(f"✅ Unblocked {c}. Active blocked list: {', '.join(sorted(config.BLOCKED_COINS)) or 'None'}")
    elif cmd == "/closeall":
        await send_telegram(await close_all_positions())
    elif cmd == "/size":
        if len(parts) < 2:
            await send_telegram("Usage: /size 20  or  /size default")
        elif parts[1] in ("default", "reset", "off"):
            config.OVERRIDE_USD_AMOUNT = None
            await send_telegram("✅ Trade size reset to TradingView JSON default.")
        else:
            try:
                val = float(parts[1])
                if val < 10.5:
                    await send_telegram("⚠️ Minimum Hyperliquid order size is $10.50.")
                else:
                    config.OVERRIDE_USD_AMOUNT = val
                    await send_telegram(f"✅ Live trade size updated to ${config.OVERRIDE_USD_AMOUNT:.2f}.")
            except ValueError:
                await send_telegram("⚠️ Invalid number. Example: /size 20")
    elif cmd == "/leverage":
        if len(parts) == 1:
            coins = get_live_alert_coins()
            prompt_txt = (
                f"⚙️ SELECT COIN FOR LEVERAGE\nLive Alert Tickers ({len(coins)}): {', '.join(coins)}\nActive Overrides: {format_leverage_summary()}"
                if coins else
                "⚙️ SELECT COIN FOR LEVERAGE\nNo live alert tickers detected yet. Once a TradingView alert fires or a position is opened, its ticker button will appear here automatically."
            )
            await send_telegram(prompt_txt, reply_markup=build_leverage_coin_kb())
        elif len(parts) == 2 and parts[1] == "clear":
            config.LEVERAGE_SETTINGS.clear()
            await send_telegram("🧹 Cleared all custom leverage overrides.")
        elif len(parts) >= 3:
            coin = parts[1].upper()
            config.ACTIVE_ALERT_COINS[coin] = time.time()
            if parts[2] == "clear":
                config.LEVERAGE_SETTINGS.pop(coin, None)
                await send_telegram(f"🧹 Cleared leverage override for {coin}.")
            else:
                try:
                    lev = int(parts[2])
                    config.LEVERAGE_SETTINGS[coin] = lev
                    res = config.exchange.update_leverage(lev, coin, is_cross=True)
                    await send_telegram(
                        f"⚙️ Updated {coin} leverage to {lev}x (Cross) & saved to LEVERAGE_SETTINGS\n"
                        f"Status: {res.get('status', 'ok') if isinstance(res, dict) else 'ok'}"
                    )
                except Exception as e:
                    await send_telegram(f"❌ Failed to update leverage: {str(e)}")
        else:
            coins = get_live_alert_coins()
            await send_telegram(
                f"⚙️ SELECT COIN FOR LEVERAGE\nLive Alert Tickers ({len(coins)}): {', '.join(coins) or 'None yet'}\nActive Overrides: {format_leverage_summary()}",
                reply_markup=build_leverage_coin_kb(),
            )
    elif cmd in ("/start", "/help"):
        await send_telegram(
            "🤖 Webberiski Command Centre + Grok Supervisor Ready!\n\n"
            "Buttons & Commands:\n"
            "• ⚙️ Leverage (/leverage) — Dynamic coin buttons from live alerts (2x/3x/5x/10x/20x/Clear)\n"
            "• 💬 Ask Grok AI (/grok) — Chat live with Grok + downloadable .txt files & 1-tap GitHub PRs\n"
            "• 🧠 Grok Audit (/audit) — AI log, code & PnL review + action buttons\n"
            "• 🤖 Fleet Health Check (/fleet) — Multi-bot Render summary\n"
            "• /unblock <COIN|all> — Re-enable a paused coin\n"
            "• /propose_pr <goal> — Draft a GitHub PR for your review\n"
            "• /size 20 | /size default"
        )


async def telegram_polling_loop():
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    while True:
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                resp = await client.get(
                    tg_url("getUpdates"),
                    params={
                        "offset": config.LAST_UPDATE_ID + 1,
                        "timeout": 25,
                        "allowed_updates": json.dumps(["message", "callback_query"]),
                    },
                )
                for upd in resp.json().get("result", []):
                    config.LAST_UPDATE_ID = upd["update_id"]
                    if "callback_query" in upd:
                        cb = upd["callback_query"]
                        if str(cb.get("message", {}).get("chat", {}).get("id", "")) == str(config.TELEGRAM_CHAT_ID):
                            await handle_inline_callback(cb)
                    elif "message" in upd:
                        msg = upd["message"]
                        if str(msg.get("chat", {}).get("id", "")) == str(config.TELEGRAM_CHAT_ID) and msg.get("text"):
                            await handle_telegram_command(msg["text"])
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError):
            await asyncio.sleep(1)
        except Exception as e:
            print("Telegram polling error:", repr(e))
            await asyncio.sleep(5)
