import json
import time
import asyncio
import secrets
from datetime import datetime
import httpx
import config
from hyperliquid_service import (
    get_live_alert_coins,
    format_leverage_summary,
    build_compact_status,
    build_scaling_projection,
    build_history_report,
    build_news_report,
    pause_underperforming_coin,
    close_worst_position,
    close_all_positions,
    apply_leverage,
    clear_leverage,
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
        [{"text": "📅 Projections"}],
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
            {"text": "📅 Projections", "callback_data": "show_projections"},
        ],
        [
            {"text": "🚨 Close Worst Position", "callback_data": "status_close_worst"},
            {"text": "💬 Ask Grok AI", "callback_data": "grok_chat_start"},
        ],
    ]
}

HISTORY_INLINE_KB = {
    "inline_keyboard": [
        [{"text": "🔄 Refresh History", "callback_data": "history_refresh"}]
    ]
}

REPORT_INLINE_KB = {
    "inline_keyboard": [
        [
            {"text": "🔄 Refresh Report", "callback_data": "report_refresh"},
            {"text": "📅 Projections", "callback_data": "show_projections"},
        ]
    ]
}

PROJECTIONS_INLINE_KB = {
    "inline_keyboard": [
        [{"text": "🔄 Refresh Projections", "callback_data": "projections_refresh"}]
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

CONFIRM_TTL_SECONDS = 60
CONFIRM_PROMPTS = {
    "close_all": (
        "⚠️ CLOSE ALL POSITIONS\n"
        "This cancels open orders and market-closes every position.\n"
        "Confirm within 60 seconds, or it will be cancelled automatically."
    ),
    "close_worst": (
        "⚠️ CLOSE WORST POSITION\n"
        "This market-closes the open position with the worst unrealised loss.\n"
        "Confirm within 60 seconds, or it will be cancelled automatically."
    ),
    "pause_worst": (
        "⚠️ PAUSE UNDERPERFORMING COIN\n"
        "This blocks the coin with the worst negative net (realised + uPnL − fees). "
        "Coins that are flat or profitable are left alone.\n"
        "Confirm within 60 seconds, or it will be cancelled automatically."
    ),
}
PENDING_CONFIRMATIONS: dict[str, dict] = {}

_tg_client: httpx.AsyncClient | None = None
_shutting_down = False
_grok_busy = False
_grok_lock = asyncio.Lock()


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


def parse_size_argument(argument: str, maximum: float) -> tuple[str, float | None]:
    """Classify a /size argument.

    Returns (code, value) where code is reset, invalid, below_min, above_max, or ok.
    """
    arg = argument.strip().lower()
    if arg in {"default", "reset", "off"}:
        return "reset", None
    try:
        value = float(arg)
    except ValueError:
        return "invalid", None
    if value < 10.5:
        return "below_min", value
    if value > maximum:
        return "above_max", value
    return "ok", value


def stage_confirmation(action: str, now: float | None = None) -> dict:
    """Arm a one-shot Confirm/Cancel keyboard. A new prompt replaces an older one for the same action."""
    now = time.time() if now is None else now
    for key, row in list(PENDING_CONFIRMATIONS.items()):
        if row["action"] == action or row["expires"] <= now:
            PENDING_CONFIRMATIONS.pop(key, None)
    token = secrets.token_hex(4)
    PENDING_CONFIRMATIONS[token] = {"action": action, "expires": now + CONFIRM_TTL_SECONDS}
    return {
        "inline_keyboard": [[
            {"text": "✅ Confirm", "callback_data": f"cfm_{token}"},
            {"text": "❌ Cancel", "callback_data": f"cx_{token}"},
        ]]
    }


def consume_confirmation(token: str, now: float | None = None) -> tuple[str, str | None]:
    """Return (ok|expired|missing, action). The token cannot be used twice."""
    now = time.time() if now is None else now
    row = PENDING_CONFIRMATIONS.pop(token, None)
    if row is None:
        return "missing", None
    if row["expires"] <= now:
        return "expired", None
    return "ok", row["action"]


def cancel_confirmation(token: str) -> None:
    PENDING_CONFIRMATIONS.pop(token, None)


def interpret_poll(status_code: int, body) -> tuple[str, list]:
    """Classify a getUpdates response as ok, conflict, or error."""
    if status_code == 409:
        return "conflict", []
    if not isinstance(body, dict):
        return "error", []
    if body.get("ok") is False:
        if body.get("error_code") == 409:
            return "conflict", []
        return "error", []
    if body.get("ok") is True:
        result = body.get("result", [])
        return "ok", result if isinstance(result, list) else []
    return "error", []


def next_poll_backoff(current: float, kind: str) -> float:
    if kind == "ok":
        return 2.0
    return min(max(current, 1.0) * 2.0, 60.0)


def tg_url(method: str) -> str:
    return f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/{method}"


def tg_client() -> httpx.AsyncClient:
    global _tg_client
    if _tg_client is None or _tg_client.is_closed:
        _tg_client = httpx.AsyncClient(timeout=httpx.Timeout(15.0, read=35.0))
    return _tg_client


async def close_tg_client() -> None:
    global _tg_client, _shutting_down
    _shutting_down = True
    client = _tg_client
    _tg_client = None
    if client is not None and not client.is_closed:
        await client.aclose()


def grok_is_busy() -> bool:
    return _grok_busy or _grok_lock.locked()


def _save_state() -> None:
    fn = getattr(config, "persist_runtime_state", None)
    if callable(fn):
        try:
            fn()
        except Exception as exc:
            print("State persist error:", repr(exc))


def _clock() -> str:
    try:
        return datetime.now(config.UK_TZ).strftime("%H:%M:%S")
    except Exception:
        return datetime.now().strftime("%H:%M:%S")


def _response_json(resp):
    try:
        return resp.json()
    except Exception:
        return None


def _log_telegram_result(method: str, data) -> None:
    if isinstance(data, dict) and data.get("ok") is False:
        description = str(data.get("description", ""))
        if "message is not modified" in description.lower():
            return
        print(f"Telegram {method} error:", description or data)


async def send_typing_action():
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    try:
        resp = await tg_client().post(
            tg_url("sendChatAction"),
            json={"chat_id": config.TELEGRAM_CHAT_ID, "action": "typing"},
            timeout=5.0,
        )
        _log_telegram_result("sendChatAction", _response_json(resp))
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
        client = tg_client()
        for idx, chunk in enumerate(chunks):
            payload = {"chat_id": config.TELEGRAM_CHAT_ID, "text": chunk}
            if idx == len(chunks) - 1 and reply_markup is not None:
                payload["reply_markup"] = reply_markup
            resp = await client.post(tg_url("sendMessage"), json=payload, timeout=15.0)
            _log_telegram_result("sendMessage", _response_json(resp))
    except Exception as exc:
        print("Telegram send error:", repr(exc))


async def send_telegram_document(filename: str, content: str, caption: str = "", reply_markup: dict | None = None):
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    try:
        files = {"document": (filename, content.encode("utf-8"), "text/plain")}
        data = {"chat_id": config.TELEGRAM_CHAT_ID, "caption": caption[:1000]}
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        resp = await tg_client().post(tg_url("sendDocument"), data=data, files=files, timeout=20.0)
        _log_telegram_result("sendDocument", _response_json(resp))
    except Exception as exc:
        print("Telegram sendDocument error:", repr(exc))


async def edit_telegram_message(message_id: int, text: str, reply_markup: dict | None = None):
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    try:
        payload = {
            "chat_id": config.TELEGRAM_CHAT_ID,
            "message_id": message_id,
            "text": text[:4000],
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        resp = await tg_client().post(tg_url("editMessageText"), json=payload, timeout=15.0)
        _log_telegram_result("editMessageText", _response_json(resp))
    except Exception as exc:
        print("Telegram edit error:", repr(exc))


async def answer_callback(callback_id: str, text: str = ""):
    try:
        payload = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        resp = await tg_client().post(tg_url("answerCallbackQuery"), json=payload, timeout=10.0)
        _log_telegram_result("answerCallbackQuery", _response_json(resp))
    except Exception as exc:
        print("Callback answer error:", repr(exc))


async def schedule_grok(working_text: str, job) -> bool:
    """Start one Grok job and return immediately so Telegram polling can continue.

    A second request while one is running is refused. The lock is taken inside
    the background task, and the busy flag is set before the first await so two
    handlers on this loop cannot both start.
    """
    global _grok_busy
    if _grok_busy or _grok_lock.locked():
        await send_telegram("⏳ Grok is already working on another request. Try again when it finishes.")
        return False
    _grok_busy = True
    await send_telegram(working_text)

    async def runner():
        global _grok_busy
        try:
            async with _grok_lock:
                await job()
        except Exception as exc:
            print("Grok job error:", repr(exc))
            await send_telegram(f"❌ Grok request failed: {exc!r}")
        finally:
            _grok_busy = False

    asyncio.create_task(runner())
    return True


async def _thread_text(builder, *args) -> str:
    try:
        return await asyncio.to_thread(builder, *args)
    except Exception as exc:
        return f"Error: {exc}"


async def ask_confirmation(action: str) -> None:
    await send_telegram(CONFIRM_PROMPTS[action], reply_markup=stage_confirmation(action))


async def execute_confirmed(action: str) -> str:
    if action == "close_all":
        return await close_all_positions()
    if action == "close_worst":
        return await close_worst_position()
    if action == "pause_worst":
        return await pause_underperforming_coin()
    return "Unknown confirmation."


async def _show_leverage_home(message_id: int | None = None) -> None:
    prompt, keyboard = await asyncio.to_thread(_leverage_home)
    if message_id:
        await edit_telegram_message(message_id, prompt, reply_markup=keyboard)
    else:
        await send_telegram(prompt, reply_markup=keyboard)


def _leverage_home() -> tuple[str, dict]:
    coins = get_live_alert_coins()
    if coins:
        prompt = (
            f"⚙️ SELECT COIN FOR LEVERAGE\nLive Alert Tickers ({len(coins)}): {', '.join(coins)}\n"
            f"Active Overrides: {format_leverage_summary()}"
        )
    else:
        prompt = (
            "⚙️ SELECT COIN FOR LEVERAGE\nNo live alert tickers detected yet. "
            "Once a TradingView alert fires or a position is opened, its ticker button will appear here automatically."
        )
    return prompt, build_leverage_coin_kb()


async def _finish_grok_text(producer, reply_markup) -> None:
    text = await producer()
    await send_telegram(text, reply_markup=reply_markup)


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
        _ok, text = await apply_leverage(coin, lev)
        keyboard = await asyncio.to_thread(build_leverage_coin_kb)
        if message_id:
            await edit_telegram_message(message_id, text, reply_markup=keyboard)
        else:
            await send_telegram(text, reply_markup=keyboard)
    elif data.startswith("lev_clear_"):
        coin = data.replace("lev_clear_", "")
        text = clear_leverage(coin)
        keyboard = await asyncio.to_thread(build_leverage_coin_kb)
        if message_id:
            await edit_telegram_message(message_id, text, reply_markup=keyboard)
    elif data == "lev_back":
        await _show_leverage_home(message_id)
    elif data == "grok_chat_start":
        config.GROK_CHAT_ACTIVE = True
        await send_telegram(
            "💬 GROK AI CHAT ACTIVE\n"
            "Ask any question or request code updates (e.g. 'send updated hyperliquid_service.txt'). Grok will attach a downloadable .txt file and a one-tap 🚀 Push Directly to GitHub PR button.\n"
            "Tap ❌ Exit Grok Chat or any menu button to return to normal mode.",
            reply_markup=GROK_CHAT_INLINE_KB,
        )
    elif data == "grok_push_pr":
        await schedule_grok(
            "⏳ Working… pushing Grok's proposed file to a GitHub pull request.",
            lambda: _finish_grok_text(push_proposed_file_to_github_pr, GROK_CHAT_INLINE_KB),
        )
    elif data == "grok_chat_clear":
        config.GROK_CHAT_HISTORY = []
        config.LAST_PROPOSED_FILE = None
        await send_telegram("🧹 Grok chat memory cleared. Ask your next question:", reply_markup=GROK_CHAT_INLINE_KB)
    elif data == "grok_chat_exit":
        config.GROK_CHAT_ACTIVE = False
        await send_telegram(
            "✅ Exited Grok AI Chat mode. Normal bot commands restored.",
            reply_markup=MAIN_MENU,
        )
    elif data == "audit_build_pr":
        goal = (
            f"Implement recommendations from latest audit: {config.LAST_AUDIT_SUMMARY[:180]}"
            if config.LAST_AUDIT_SUMMARY else
            "Optimise execution safety, logging, and risk controls"
        )

        async def _job(goal=goal):
            await _finish_grok_text(lambda: create_grok_pull_request(goal), AUDIT_INLINE_KB)

        await schedule_grok("⏳ Working… Grok is drafting a GitHub pull request from the audit.", _job)
    elif data == "audit_pause_worst":
        await ask_confirmation("pause_worst")
    elif data == "audit_render_logs":
        await schedule_grok(
            "⏳ Working… pulling recent Render logs for Grok.",
            lambda: _finish_grok_text(deep_dive_render_logs, AUDIT_INLINE_KB),
        )
    elif data == "audit_optimise_sizes":
        await schedule_grok(
            "⏳ Working… calculating minimum step values and trade sizes.",
            lambda: _finish_grok_text(optimise_trade_sizes, AUDIT_INLINE_KB),
        )
    elif data == "news_risk_check":
        await schedule_grok(
            "⏳ Working… Grok is checking today's macro and crypto risks.",
            lambda: _finish_grok_text(grok_market_risk_check, NEWS_INLINE_KB),
        )
    elif data == "status_refresh":
        if message_id:
            text = await _thread_text(build_compact_status, f"📊 LIVE BOT STATUS (Refreshed {_clock()})", True)
            await edit_telegram_message(message_id, text, reply_markup=STATUS_INLINE_KB)
    elif data == "history_refresh":
        if message_id:
            text = await _thread_text(build_history_report, True)
            await edit_telegram_message(message_id, text, reply_markup=HISTORY_INLINE_KB)
    elif data == "report_refresh":
        if message_id:
            text = await _thread_text(build_compact_status, f"📅 ACCOUNT SUMMARY (Refreshed {_clock()})", True)
            await edit_telegram_message(message_id, text, reply_markup=REPORT_INLINE_KB)
    elif data == "show_projections":
        text = await _thread_text(lambda: build_scaling_projection(force=False))
        await send_telegram(text, reply_markup=PROJECTIONS_INLINE_KB)
    elif data == "projections_refresh":
        text = await _thread_text(lambda: build_scaling_projection(force=True))
        if message_id:
            await edit_telegram_message(message_id, text, reply_markup=PROJECTIONS_INLINE_KB)
        else:
            await send_telegram(text, reply_markup=PROJECTIONS_INLINE_KB)
    elif data == "status_close_worst":
        await ask_confirmation("close_worst")
    elif data.startswith("cfm_"):
        status, action = consume_confirmation(data[4:])
        if status != "ok":
            note = (
                "⌛ That confirmation expired after 60 seconds. Nothing was changed."
                if status == "expired" else
                "This confirmation is no longer active. Nothing was changed."
            )
            if message_id:
                await edit_telegram_message(message_id, note)
            else:
                await send_telegram(note)
            return
        if message_id:
            await edit_telegram_message(message_id, "⏳ Working…")
        result = await execute_confirmed(action or "")
        markup = AUDIT_INLINE_KB if action == "pause_worst" else STATUS_INLINE_KB
        if message_id:
            await edit_telegram_message(message_id, result, reply_markup=markup)
        else:
            await send_telegram(result, reply_markup=markup)
    elif data.startswith("cx_"):
        cancel_confirmation(data[3:])
        if message_id:
            await edit_telegram_message(message_id, "Cancelled. Nothing was changed.")
        else:
            await send_telegram("Cancelled. Nothing was changed.")


def _chat_kwargs():
    return {
        "send_text_fn": send_telegram,
        "send_doc_fn": send_telegram_document,
        "chat_kb": GROK_CHAT_INLINE_KB,
        "chat_with_pr_kb": GROK_CHAT_PR_INLINE_KB,
    }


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
        "📅 projections": "/projections",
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
        async def _chat(user_text=raw):
            await run_grok_chat_turn(user_text, **_chat_kwargs())

        await schedule_grok("⏳ Working on your Grok reply…", _chat)
        return

    if cmd != "/grok":
        config.GROK_CHAT_ACTIVE = False

    if cmd == "/grok":
        if len(parts) > 1:
            config.GROK_CHAT_ACTIVE = True
            question = " ".join(raw.split()[1:])

            async def _chat(user_text=question):
                await run_grok_chat_turn(user_text, **_chat_kwargs())

            await schedule_grok("⏳ Working on your Grok reply…", _chat)
        else:
            config.GROK_CHAT_ACTIVE = True
            await send_telegram(
                "💬 GROK AI CHAT ACTIVE\n"
                "Ask anything or request code changes (e.g. 'send updated main.txt'). Grok will attach a downloadable .txt file and a one-tap 🚀 Push Directly to GitHub PR button.\n"
                "Tap ❌ Exit Grok Chat or any menu button when you're done.",
                reply_markup=GROK_CHAT_INLINE_KB,
            )
    elif cmd == "/status":
        text = await _thread_text(build_compact_status, "📊 LIVE BOT STATUS", False)
        await send_telegram(text, reply_markup=STATUS_INLINE_KB)
    elif cmd == "/history":
        await send_telegram(await _thread_text(build_history_report, False), reply_markup=HISTORY_INLINE_KB)
    elif cmd == "/report":
        text = await _thread_text(build_compact_status, "📅 08:00 UK ACCOUNT SUMMARY", False)
        await send_telegram(text, reply_markup=REPORT_INLINE_KB)
    elif cmd == "/projections":
        text = await _thread_text(lambda: build_scaling_projection(force=False))
        await send_telegram(text, reply_markup=PROJECTIONS_INLINE_KB)
    elif cmd == "/news":
        await send_telegram(await build_news_report(), reply_markup=NEWS_INLINE_KB)
    elif cmd == "/audit":
        await schedule_grok(
            "⏳ Working… Grok is auditing your Hyperliquid fills, Render logs and repo code.",
            lambda: _finish_grok_text(run_grok_audit, AUDIT_INLINE_KB),
        )
    elif cmd == "/fleet":
        await schedule_grok(
            "⏳ Working… checking fleet health across the configured Render bots.",
            lambda: _finish_grok_text(run_fleet_health_check, None),
        )
    elif cmd == "/propose_pr":
        goal = " ".join(raw.split()[1:]) if len(parts) > 1 else "Optimise execution safety, logging, and risk controls"

        async def _job(goal=goal):
            await _finish_grok_text(lambda: create_grok_pull_request(goal), AUDIT_INLINE_KB)

        await schedule_grok(f"⏳ Working… Grok is drafting a GitHub pull request for: {goal}", _job)
    elif cmd == "/pause":
        config.BOT_PAUSED = True
        _save_state()
        await send_telegram("⏸ Bot PAUSED. New entries blocked; exits & native TP/SL remain active.")
    elif cmd == "/resume":
        config.BOT_PAUSED = False
        _save_state()
        await send_telegram("🟢 Bot RESUMED. Ready for new TradingView signals.")
    elif cmd == "/unblock":
        if len(parts) < 2:
            await send_telegram(f"Blocked coins: {', '.join(sorted(config.BLOCKED_COINS)) or 'None'}\nUsage: /unblock ZEC or /unblock all")
        elif parts[1] == "all":
            config.BLOCKED_COINS.clear()
            _save_state()
            await send_telegram("✅ Cleared all blocked coins.")
        else:
            coin = parts[1].upper()
            config.BLOCKED_COINS.discard(coin)
            _save_state()
            await send_telegram(f"✅ Unblocked {coin}. Active blocked list: {', '.join(sorted(config.BLOCKED_COINS)) or 'None'}")
    elif cmd == "/closeall":
        await ask_confirmation("close_all")
    elif cmd == "/size":
        if len(parts) < 2:
            await send_telegram("Usage: /size 20  or  /size default")
        else:
            maximum = float(getattr(config, "MAX_USD_AMOUNT", 250) or 250)
            code, value = parse_size_argument(parts[1], maximum)
            if code == "reset":
                config.OVERRIDE_USD_AMOUNT = None
                _save_state()
                await send_telegram("✅ Trade size reset to TradingView JSON default.")
            elif code == "invalid":
                await send_telegram("⚠️ Invalid number. Example: /size 20")
            elif code == "below_min":
                await send_telegram("⚠️ Minimum Hyperliquid order size is $10.50.")
            elif code == "above_max":
                await send_telegram(
                    f"⚠️ ${value:.2f} is above the size cap of ${maximum:.2f}. "
                    "Set MAX_USD_AMOUNT on Render if you want a higher limit. The size was not changed."
                )
            else:
                config.OVERRIDE_USD_AMOUNT = value
                _save_state()
                await send_telegram(f"✅ Live trade size updated to ${config.OVERRIDE_USD_AMOUNT:.2f}.")
    elif cmd == "/leverage":
        if len(parts) == 1:
            await _show_leverage_home()
        elif len(parts) == 2 and parts[1] == "clear":
            await send_telegram(clear_leverage(None))
        elif len(parts) >= 3:
            coin = parts[1].upper()
            config.ACTIVE_ALERT_COINS[coin] = time.time()
            if parts[2] == "clear":
                await send_telegram(clear_leverage(coin))
            else:
                try:
                    lev = int(parts[2])
                except ValueError:
                    await send_telegram(f"❌ Failed to update leverage: invalid leverage '{parts[2]}'")
                else:
                    _ok, text = await apply_leverage(coin, lev)
                    await send_telegram(text)
        else:
            await _show_leverage_home()
    elif cmd in ("/start", "/help"):
        await send_telegram(
            "🤖 Webberiski Command Centre + Grok Supervisor Ready!\n\n"
            "Buttons & Commands:\n"
            "• 📊 Status — compact equity, positions, paused coins, and leverage\n"
            "• 📅 Projections — actual P&L, $333 view, $1000 weights, and the 4-week projection\n"
            "• ⚙️ Leverage (/leverage) — Dynamic coin buttons from live alerts (2x/3x/5x/10x/20x/Clear)\n"
            "• 💬 Ask Grok AI (/grok) — Chat live with Grok + downloadable .txt files & 1-tap GitHub PRs\n"
            "• 🧠 Grok Audit (/audit) — AI log, code & PnL review + action buttons\n"
            "• 🤖 Fleet Health Check (/fleet) — Multi-bot Render summary\n"
            "• 🚨 Close All, Close Worst, and Pause Underperforming Coin ask you to confirm within 60 seconds\n"
            "• /unblock <COIN|all> — Re-enable a paused coin\n"
            "• /propose_pr <goal> — Draft a GitHub PR for your review\n"
            "• /size 20 | /size default — size cap defaults to $250 (MAX_USD_AMOUNT)",
            reply_markup=MAIN_MENU,
        )


async def dispatch_update(upd: dict) -> None:
    if "callback_query" in upd:
        cb = upd["callback_query"]
        if str(cb.get("message", {}).get("chat", {}).get("id", "")) == str(config.TELEGRAM_CHAT_ID):
            await handle_inline_callback(cb)
    elif "message" in upd:
        msg = upd["message"]
        if str(msg.get("chat", {}).get("id", "")) == str(config.TELEGRAM_CHAT_ID) and msg.get("text"):
            await handle_telegram_command(msg["text"])


async def handle_update_batch(updates) -> None:
    """One failed update must not drop the rest of the batch."""
    for upd in updates:
        try:
            config.LAST_UPDATE_ID = int(upd["update_id"])
            await dispatch_update(upd)
        except Exception as exc:
            print(f"Telegram update {upd.get('update_id')} failed:", repr(exc))


async def discard_pending_updates(client=None) -> int | None:
    """Acknowledge queued Telegram updates without acting on them.

    offset -1 returns the newest queued update and forgets the earlier ones.
    A follow-up with last_id + 1 confirms that newest update so it is not
    delivered again when polling starts. Returns the dropped update id, if any.
    """
    client = client or tg_client()
    resp = await client.get(
        tg_url("getUpdates"),
        params={
            "offset": -1,
            "timeout": 0,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        },
        timeout=10.0,
    )
    data = _response_json(resp)
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise RuntimeError(f"getUpdates failed while dropping pending updates: {data}")
    result = data.get("result") or []
    if not result:
        print("No pending Telegram updates at startup.")
        return None
    last_id = int(result[-1]["update_id"])
    config.LAST_UPDATE_ID = last_id
    await client.get(
        tg_url("getUpdates"),
        params={"offset": last_id + 1, "timeout": 0},
        timeout=10.0,
    )
    print(f"Dropped pending Telegram updates through id {last_id}. They will not be replayed.")
    return last_id


async def telegram_polling_loop():
    global _shutting_down
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    _shutting_down = False
    client = tg_client()
    for _attempt in range(3):
        if _shutting_down:
            return
        try:
            await discard_pending_updates(client)
            break
        except Exception as exc:
            print("Drop pending updates failed:", repr(exc))
            await asyncio.sleep(2)
    backoff = 2.0
    while not _shutting_down:
        try:
            if client.is_closed:
                client = tg_client()
            resp = await client.get(
                tg_url("getUpdates"),
                params={
                    "offset": config.LAST_UPDATE_ID + 1,
                    "timeout": 25,
                    "allowed_updates": json.dumps(["message", "callback_query"]),
                },
                timeout=35.0,
            )
            body = _response_json(resp)
            kind, updates = interpret_poll(resp.status_code, body)
            if kind == "ok":
                backoff = 2.0
                await handle_update_batch(updates)
            elif kind == "conflict":
                print("Telegram polling conflict (HTTP 409): another getUpdates client is running. Backing off.")
                await asyncio.sleep(backoff)
                backoff = next_poll_backoff(backoff, kind)
            else:
                description = body.get("description") if isinstance(body, dict) else getattr(resp, "text", "")[:200]
                print(f"Telegram getUpdates error (HTTP {resp.status_code}): {description}")
                await asyncio.sleep(backoff)
                backoff = next_poll_backoff(backoff, "error")
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError):
            if _shutting_down:
                return
            await asyncio.sleep(1)
        except Exception as exc:
            if _shutting_down:
                return
            print("Telegram polling error:", repr(exc))
            await asyncio.sleep(backoff)
            backoff = next_poll_backoff(backoff, "error")
