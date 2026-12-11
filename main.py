import os
import time
import json
import base64
import asyncio
import xml.etree.ElementTree as ET
from datetime import datetime, date
from zoneinfo import ZoneInfo
import httpx
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants

app = FastAPI()

SECRET_PASSPHRASE = os.environ["WEBHOOK_SECRET"]
MAIN_ADDRESS = os.environ["HL_MAIN_ADDRESS"]
API_PRIVATE_KEY = os.environ["HL_API_PRIVATE_KEY"]
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
API_EXPIRY_STR = os.environ.get("API_EXPIRY_DATE", "2027-06-06")

XAI_API_KEY = os.environ.get("XAI_API_KEY", "")
XAI_MODEL = os.environ.get("XAI_MODEL", "grok-4.3")
RENDER_API_KEY = os.environ.get("RENDER_API_KEY", "")
RENDER_SERVICE_ID = os.environ.get("RENDER_SERVICE_ID", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "DayyleWebber/hyperliquid-webhook")
FLEET_URLS = [u.strip() for u in os.environ.get("FLEET_URLS", "").split(",") if u.strip()]
INITIAL_COINS = [c.strip().upper() for c in os.environ.get("ALERT_COINS", "").split(",") if c.strip()]

USE_TESTNET = os.environ.get("USE_TESTNET", "true").lower() == "true"
BASE_URL = constants.TESTNET_API_URL if USE_TESTNET else constants.MAINNET_API_URL

api_wallet = Account.from_key(API_PRIVATE_KEY)
info = Info(BASE_URL, skip_ws=True)
exchange = Exchange(api_wallet, BASE_URL, account_address=MAIN_ADDRESS)

BOT_PAUSED = False
OVERRIDE_USD_AMOUNT: float | None = None
BLOCKED_COINS: set[str] = set()
LEVERAGE_SETTINGS: dict[str, int] = {}
ACTIVE_ALERT_COINS: dict[str, float] = {}
GROK_CHAT_ACTIVE = False
GROK_CHAT_HISTORY: list[dict] = []
LAST_AUDIT_SUMMARY: str = ""
LAST_UPDATE_ID = 0
UK_TZ = ZoneInfo("Europe/London")

RECENT_WEBHOOKS: dict[tuple[str, str], float] = {}
DUPLICATE_COOLDOWN_SECONDS = 15.0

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
    for coin, _ts in sorted(ACTIVE_ALERT_COINS.items(), key=lambda x: x[1], reverse=True):
        add_coin(coin)

    # 2. Tickers with active leverage overrides or paused states
    for coin in sorted(LEVERAGE_SETTINGS.keys()):
        add_coin(coin)
    for coin in sorted(BLOCKED_COINS):
        add_coin(coin)

    # 3. Tickers with currently open Hyperliquid positions
    try:
        state = info.user_state(MAIN_ADDRESS)
        for item in state.get("assetPositions", []):
            pos = item.get("position", {})
            if float(pos.get("szi", 0)) != 0:
                add_coin(pos.get("coin"))
    except Exception as e:
        print("Live position coin discovery error:", repr(e))

    # 4. Tickers seen in recent Hyperliquid fills (survives server restarts automatically)
    try:
        for f in info.user_fills(MAIN_ADDRESS)[:40]:
            add_coin(f.get("coin"))
    except Exception as e:
        print("Recent fills coin discovery error:", repr(e))

    # 5. Optional seed list via ALERT_COINS env var if set
    for coin in INITIAL_COINS:
        add_coin(coin)

    return discovered

def build_leverage_coin_kb() -> dict:
    """Dynamically builds inline coin buttons strictly from live alert tickers."""
    coins = get_live_alert_coins()
    rows = []
    # Arrange up to 3 buttons per row so 1 to 10+ coins look clean on mobile
    for i in range(0, len(coins), 3):
        chunk = coins[i:i + 3]
        rows.append([
            {
                "text": f"{c} ({LEVERAGE_SETTINGS[c]}x)" if c in LEVERAGE_SETTINGS else c,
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

def normalize_cmd_text(text: str) -> str:
    """Strips invisible Unicode variation selectors (e.g. U+FE0F on ⚙️) and normalises whitespace."""
    cleaned = text.replace("\ufe0f", "").replace("\ufe0e", "")
    return " ".join(cleaned.strip().lower().split())

def tg_url(method: str) -> str:
    return "https://" + "api.telegram.org/bot" + f"{TELEGRAM_BOT_TOKEN}/{method}"

async def send_telegram(message: str, reply_markup: dict | None = None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    chunks = [message[i:i+3900] for i in range(0, len(message), 3900)] or [message]
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            for idx, chunk in enumerate(chunks):
                payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk}
                if idx == len(chunks) - 1:
                    payload["reply_markup"] = reply_markup if reply_markup is not None else MAIN_MENU
                await client.post(tg_url("sendMessage"), json=payload)
    except Exception as e:
        print("Telegram send error:", repr(e))

async def send_typing_action():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(tg_url("sendChatAction"), json={"chat_id": TELEGRAM_CHAT_ID, "action": "typing"})
    except Exception:
        pass

async def edit_telegram_message(message_id: int, text: str, reply_markup: dict | None = None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            payload = {
                "chat_id": TELEGRAM_CHAT_ID,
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

def get_coin_decimals(coin: str) -> int:
    for asset in info.meta()["universe"]:
        if asset["name"] == coin:
            return asset["szDecimals"]
    return 1

def round_hl_price(price: float, sz_decimals: int) -> float:
    return round(float(f"{price:.5g}"), max(0, 6 - sz_decimals))

def cancel_open_orders_for_coin(coin: str):
    try:
        for order in info.open_orders(MAIN_ADDRESS):
            if order.get("coin") == coin:
                exchange.cancel(coin, order["oid"])
    except Exception as e:
        print(f"Cancel error {coin}:", repr(e))

def get_days_until_expiry() -> int:
    try:
        return (date.fromisoformat(API_EXPIRY_STR) - datetime.now(UK_TZ).date()).days
    except Exception:
        return -1

def format_leverage_summary() -> str:
    if not LEVERAGE_SETTINGS:
        return "Exchange Default (No overrides)"
    return ", ".join(f"{c}: {lev}x" for c, lev in sorted(LEVERAGE_SETTINGS.items()))

def build_status_report(title: str = "📊 BOT STATUS REPORT") -> str:
    state = info.user_state(MAIN_ADDRESS)
    equity = float(state.get("marginSummary", {}).get("accountValue", 0))
    withdrawable = float(state.get("withdrawable", 0))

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
    expiry_line = f"{days_left} days left ({API_EXPIRY_STR})" if days_left >= 0 else "Unknown"
    if 0 <= days_left <= 7:
        expiry_line += " ⚠️ RENEW SOON!"

    mode = "⏸ PAUSED" if BOT_PAUSED else "🟢 ACTIVE"
    net = "Testnet" if USE_TESTNET else "Mainnet"
    size_txt = f"${OVERRIDE_USD_AMOUNT:.2f} (Telegram override)" if OVERRIDE_USD_AMOUNT else "TradingView JSON default"
    blocked_txt = ", ".join(sorted(BLOCKED_COINS)) if BLOCKED_COINS else "None"
    lev_txt = format_leverage_summary()
    detected_txt = ", ".join(get_live_alert_coins()) or "None detected yet"

    return (
        f"{title}\nState: {mode} ({net})\nTrade Size: {size_txt}\n"
        f"Live Alert Tickers: {detected_txt}\n"
        f"Leverage Overrides: {lev_txt}\n"
        f"Paused Coins: {blocked_txt}\n"
        f"Account Equity: ${equity:.2f}\nAvailable Margin: ${withdrawable:.2f}\n\n"
        f"Open Positions:\n{pos_text}\n\n🔑 API Key Expiry: {expiry_line}"
    )

def build_history_report() -> str:
    fills = info.user_fills(MAIN_ADDRESS)
    if not fills:
        return "📈 RECENT TRADE HISTORY\nNo completed fills found yet."
    recent = fills[:10]
    lines, total_pnl, wins, closed = [], 0.0, 0, 0
    for f in recent:
        side = "BUY" if f.get("side") == "B" else "SELL"
        pnl, fee = float(f.get("closedPnl", 0)), float(f.get("fee", 0))
        net = pnl - fee
        if pnl != 0:
            closed += 1
            total_pnl += net
            wins += 1 if net > 0 else 0
            lines.append(f"• {f.get('coin')} {side} {float(f.get('sz', 0))} @ ${float(f.get('px', 0))} | Net PnL: ${net:+.2f}")
        else:
            lines.append(f"• {f.get('coin')} {side} {float(f.get('sz', 0))} @ ${float(f.get('px', 0))} (Entry, fee: -${fee:.2f})")
    win_rate = f"{(wins / closed * 100):.0f}%" if closed > 0 else "N/A"
    return f"📈 LAST {len(recent)} FILLS\nRealised Net PnL: ${total_pnl:+.2f} | Win Rate: {win_rate}\n\n" + "\n".join(lines)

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

async def fetch_recent_render_logs(limit: int = 50) -> str:
    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        return "Render API credentials not configured."
    headers = {"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            svc_resp = await client.get(f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}", headers=headers)
            if svc_resp.status_code != 200:
                return f"Could not fetch Render service metadata (HTTP {svc_resp.status_code})."
            owner_id = svc_resp.json().get("ownerId", "")
            params = {"ownerId": owner_id, "resource": RENDER_SERVICE_ID, "limit": limit, "direction": "backward"}
            log_resp = await client.get("https://api.render.com/v1/logs", headers=headers, params=params)
            if log_resp.status_code != 200:
                return f"Could not fetch Render logs (HTTP {log_resp.status_code})."
            logs_data = log_resp.json().get("logs", [])
            lines = [f"[{item.get('timestamp', '')}] {item.get('message', '')}" for item in logs_data]
            return "\n".join(lines) if lines else "No recent log lines returned."
    except Exception as e:
        return f"Render log fetch error: {repr(e)}"

def get_local_repo_snapshot() -> str:
    parts = []
    try:
        for fname in ("main.py", "requirements.txt"):
            if os.path.exists(fname):
                with open(fname, "r", encoding="utf-8") as f:
                    content = f.read()
                parts.append(f"--- {fname} ({len(content.splitlines())} lines) ---\n{content}")
    except Exception as e:
        parts.append(f"Local file read error: {repr(e)}")
    return "\n\n".join(parts)

async def fetch_github_repo_files() -> str:
    if GITHUB_TOKEN:
        gh_headers = {
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        repo_api = f"https://api.github.com/repos/{GITHUB_REPO}"
        fetched = []
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                for fname in ("main.py", "requirements.txt"):
                    resp = await client.get(f"{repo_api}/contents/{fname}?ref=main", headers=gh_headers)
                    if resp.status_code == 200:
                        raw_b64 = resp.json().get("content", "")
                        decoded = base64.b64decode(raw_b64).decode("utf-8")
                        fetched.append(f"--- GITHUB {GITHUB_REPO}/{fname} ---\n{decoded}")
                    else:
                        fetched.append(f"--- GITHUB {fname}: HTTP {resp.status_code} ---")
            if fetched:
                return "\n\n".join(fetched)
        except Exception as e:
            return f"GitHub API read error: {repr(e)}\n\n{get_local_repo_snapshot()}"
    return get_local_repo_snapshot()

async def ask_grok(system_prompt: str, user_prompt: str, history: list[dict] | None = None) -> str:
    if not XAI_API_KEY:
        return "⚠️ XAI_API_KEY is not set in Render Environment Variables."
    headers = {"Authorization": f"Bearer {XAI_API_KEY}", "Content-Type": "application/json"}
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history[-10:])
    messages.append({"role": "user", "content": user_prompt})
    payload = {
        "model": XAI_MODEL,
        "messages": messages,
        "temperature": 0.25,
    }
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post("https://api.x.ai/v1/chat/completions", headers=headers, json=payload)
            if resp.status_code != 200:
                return f"❌ xAI API Error (HTTP {resp.status_code}): {resp.text[:350]}"
            data = resp.json()
            return data["choices"][0]["message"]["content"]
    except Exception as e:
        return f"❌ Grok request failed: {repr(e)}"

async def run_grok_chat_turn(user_text: str):
    global GROK_CHAT_HISTORY
    await send_typing_action()
    try:
        try:
            live_status = build_status_report("LIVE BOT CONTEXT")
        except Exception as e:
            live_status = f"Live status unavailable ({repr(e)})"

        try:
            recent_fills = json.dumps(info.user_fills(MAIN_ADDRESS)[:8])
        except Exception:
            recent_fills = "[]"

        repo_code = await fetch_github_repo_files()
        active_coins_str = ", ".join(get_live_alert_coins()) or "none yet"

        sys_prompt = (
            f"You are Grok AI embedded inside the user's Telegram trading command centre for their Hyperliquid bot ({GITHUB_REPO}, live alert tickers: {active_coins_str}). "
            "You HAVE direct read access to their live running repository files (`main.py` and `requirements.txt`), live Hyperliquid account state, and recent fills below. "
            "Use this exact code and account context to answer any questions about how the bot works, bugs, improvements, trading strategy, or general topics clearly and concisely.\n\n"
            f"{live_status}\nRECENT FILLS: {recent_fills}\n\n"
            f"REPOSITORY CODE ({GITHUB_REPO}):\n{repo_code[:24000]}"
        )
        reply = await ask_grok(sys_prompt, user_text, history=GROK_CHAT_HISTORY)
        GROK_CHAT_HISTORY.append({"role": "user", "content": user_text})
        GROK_CHAT_HISTORY.append({"role": "assistant", "content": reply})
        await send_telegram(reply, reply_markup=GROK_CHAT_INLINE_KB)
    except Exception as e:
        await send_telegram(f"❌ Grok chat error: {repr(e)}", reply_markup=GROK_CHAT_INLINE_KB)

async def run_grok_audit() -> str:
    global LAST_AUDIT_SUMMARY
    fills = info.user_fills(MAIN_ADDRESS)[:30]
    fills_summary = [
        {
            "coin": f.get("coin"),
            "side": f.get("side"),
            "sz": f.get("sz"),
            "px": f.get("px"),
            "closedPnl": f.get("closedPnl"),
            "fee": f.get("fee"),
        }
        for f in fills
    ]
    recent_logs = await fetch_recent_render_logs(50)
    status_snapshot = build_status_report("SNAPSHOT")
    repo_code = await fetch_github_repo_files()

    sys_prompt = "You are an expert quantitative crypto systems engineer supervising a live Hyperliquid perpetuals bot receiving TradingView webhooks on FastAPI and Render. You can see the live repo code, fills, and Render logs. Be concise, practical, and direct. Analyse: (1) Server log health and any hidden errors, (2) Per-coin PnL, fee drag, and win/loss ratios, (3) Concrete parameter or code improvements. Format cleanly for Telegram under 2500 characters."
    user_prompt = (
        f"CURRENT ACCOUNT & BOT STATUS:\n{status_snapshot}\n\n"
        f"LAST 30 HYPERLIQUID FILLS:\n{json.dumps(fills_summary)}\n\n"
        f"RECENT RENDER SERVER LOGS:\n{recent_logs[:3000]}\n\n"
        f"LIVE REPO CODE:\n{repo_code[:16000]}"
    )
    analysis = await ask_grok(sys_prompt, user_prompt)
    LAST_AUDIT_SUMMARY = analysis
    return f"🧠 GROK SUPERVISOR AUDIT\n\n{analysis}"

async def pause_underperforming_coin() -> str:
    fills = info.user_fills(MAIN_ADDRESS)[:40]
    coin_net: dict[str, float] = {}
    for f in fills:
        c = f.get("coin")
        if not c or c in BLOCKED_COINS:
            continue
        net = float(f.get("closedPnl", 0)) - float(f.get("fee", 0))
        coin_net[c] = coin_net.get(c, 0.0) + net

    for item in info.user_state(MAIN_ADDRESS).get("assetPositions", []):
        pos = item.get("position", {})
        c = pos.get("coin")
        if c and c not in BLOCKED_COINS and float(pos.get("szi", 0)) != 0:
            coin_net[c] = coin_net.get(c, 0.0) + float(pos.get("unrealizedPnl", 0))

    if not coin_net:
        return "ℹ️ No active unblocked coins found to evaluate."

    worst_coin = min(coin_net, key=coin_net.get)
    worst_val = coin_net[worst_coin]
    BLOCKED_COINS.add(worst_coin)
    return (
        f"⏸ PAUSED UNDERPERFORMING COIN: {worst_coin}\n"
        f"Recent Net Performance (Realised + uPnL - Fees): ${worst_val:+.2f}\n"
        f"Blocked Coins: {', '.join(sorted(BLOCKED_COINS))}\n"
        f"Profitable coins will continue trading normally. Use /unblock {worst_coin} to re-enable."
    )

async def deep_dive_render_logs() -> str:
    logs = await fetch_recent_render_logs(100)
    sys_prompt = "You are a senior DevOps & FastAPI reliability engineer. Inspect these Render server logs for warnings, timeouts, HTTP errors, latency spikes, or duplicate webhook blocks. Give a clear, plain-English diagnosis under 2000 characters."
    diagnosis = await ask_grok(sys_prompt, f"LAST 100 RENDER LOG LINES:\n{logs[:4000]}")
    return f"🔍 DEEP-DIVE RENDER LOGS\n\n{diagnosis}"

async def optimise_trade_sizes() -> str:
    state = info.user_state(MAIN_ADDRESS)
    equity = float(state.get("marginSummary", {}).get("accountValue", 0))
    mids = info.all_mids()
    coins = get_live_alert_coins() or ["LINK", "BNB", "ZEC"]
    coin_specs = []
    for c in coins:
        price = float(mids.get(c, 0))
        dec = get_coin_decimals(c)
        min_step = 10 ** (-dec)
        min_step_usd = round(min_step * price, 4)
        coin_specs.append({
            "coin": c,
            "live_price": price,
            "szDecimals": dec,
            "min_step_qty": min_step,
            "min_step_usd": min_step_usd,
        })
    sys_prompt = "You are a quantitative Hyperliquid execution specialist. Calculate each coin's minimum step value (szDecimals * price) vs current account equity, explain any step-rounding distortion (e.g. minimum order increments forcing oversized positions on small accounts), and recommend exact USD order sizes per coin to minimise fee drag. Keep under 2000 characters."
    user_prompt = f"CURRENT EQUITY: ${equity:.2f}\nCURRENT OVERRIDE: {OVERRIDE_USD_AMOUNT}\nCOIN SPECS:\n{json.dumps(coin_specs, indent=2)}"
    advice = await ask_grok(sys_prompt, user_prompt)
    return f"📏 OPTIMISED TRADE SIZES\n\n{advice}"

async def grok_market_risk_check() -> str:
    news_digest = await build_news_report()
    status_snapshot = build_status_report("OPEN POSITIONS")
    sys_prompt = "You are a crypto macro risk analyst. Review the live headlines and the user's open Hyperliquid positions. Answer directly: Are any major macro events (CPI, Fed, SEC, hacks, exploits) happening or imminent today that warrant pausing new entries? Give a clear GO / CAUTION / PAUSE verdict under 1800 characters."
    verdict = await ask_grok(sys_prompt, f"{status_snapshot}\n\n{news_digest}")
    return f"🧠 GROK MARKET RISK CHECK\n\n{verdict}"

async def close_worst_position() -> str:
    try:
        losers = []
        for item in info.user_state(MAIN_ADDRESS).get("assetPositions", []):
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
        exchange.market_close(worst_coin)
        return f"🚨 Closed worst losing position: {worst_coin} (uPnL: ${worst_pnl:+.2f}).\nAll other positions left open."
    except Exception as e:
        return f"❌ Error closing worst position: {str(e)}"

async def run_fleet_health_check() -> str:
    urls = FLEET_URLS if FLEET_URLS else ["http://127.0.0.1:8000/"]
    fleet_data = {}
    async with httpx.AsyncClient(timeout=10.0) as client:
        for url in urls:
            try:
                r = await client.get(url)
                fleet_data[url] = r.json()
            except Exception as e:
                fleet_data[url] = {"error": str(e)}

    local_status = build_status_report("PRIMARY NODE")
    sys_prompt = "You are a multi-bot crypto fleet supervisor. Summarise total equity, paused states, API key expiry countdowns, and combined PnL across all reported Render bot endpoints into a single clean Telegram summary card under 2000 characters."
    summary = await ask_grok(sys_prompt, f"FLEET ENDPOINT RESPONSES:\n{json.dumps(fleet_data, indent=2)}\n\nPRIMARY NODE DETAILS:\n{local_status}")
    return f"🤖 FLEET HEALTH CHECK\n\n{summary}"

async def create_grok_pull_request(goal: str = "Optimise execution safety, logging, and risk controls") -> str:
    if not XAI_API_KEY:
        return "⚠️ XAI_API_KEY is missing in Render."
    if not GITHUB_TOKEN:
        return "⚠️ GITHUB_TOKEN is missing in Render. Add a Fine-Grained GitHub token with Contents and Pull Requests Read/Write access."

    gh_headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    repo_api = f"https://api.github.com/repos/{GITHUB_REPO}"

    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            ref_resp = await client.get(f"{repo_api}/git/ref/heads/main", headers=gh_headers)
            if ref_resp.status_code != 200:
                return f"❌ GitHub branch lookup failed (HTTP {ref_resp.status_code}): {ref_resp.text[:200]}"
            main_sha = ref_resp.json()["object"]["sha"]

            file_resp = await client.get(f"{repo_api}/contents/main.py?ref=main", headers=gh_headers)
            if file_resp.status_code != 200:
                return f"❌ Could not read main.py from GitHub (HTTP {file_resp.status_code})."
            file_json = file_resp.json()
            file_sha = file_json["sha"]
            current_code = base64.b64decode(file_json["content"]).decode("utf-8")

            fills = info.user_fills(MAIN_ADDRESS)[:20]
            logs = await fetch_recent_render_logs(50)
            sys_prompt = "You are a senior Python FastAPI and Hyperliquid SDK developer. Review main.py, recent fills, and logs. Apply safe, clean improvements matching the user goal without breaking any existing environment variables, Telegram commands, or webhook endpoints. Return ONLY valid JSON with two keys: summary (short bullet list of changes for the PR description) and code (the complete updated main.py)."
            user_prompt = (
                f"GOAL: {goal}\n\nRECENT FILLS: {json.dumps(fills[:15])}\n\n"
                f"RECENT LOGS:\n{logs[:2500]}\n\nCURRENT main.py:\n{current_code}"
            )
            raw_reply = await ask_grok(sys_prompt, user_prompt)
            cleaned = raw_reply.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            parsed = json.loads(cleaned)
            new_code = parsed["code"]
            pr_summary = parsed.get("summary", "Automated code improvement proposed by Grok Supervisor.")

            branch_name = f"grok-improve-{datetime.now(UK_TZ).strftime('%Y%m%d-%H%M%S')}"
            br_resp = await client.post(
                f"{repo_api}/git/refs",
                headers=gh_headers,
                json={"ref": f"refs/heads/{branch_name}", "sha": main_sha},
            )
            if br_resp.status_code not in (200, 201):
                return f"❌ Failed to create GitHub branch (HTTP {br_resp.status_code}): {br_resp.text[:200]}"

            encoded_code = base64.b64encode(new_code.encode("utf-8")).decode("utf-8")
            put_resp = await client.put(
                f"{repo_api}/contents/main.py",
                headers=gh_headers,
                json={
                    "message": f"Grok Supervisor: {goal[:60]}",
                    "content": encoded_code,
                    "sha": file_sha,
                    "branch": branch_name,
                },
            )
            if put_resp.status_code not in (200, 201):
                return f"❌ Failed to commit code to branch (HTTP {put_resp.status_code}): {put_resp.text[:200]}"

            pr_resp = await client.post(
                f"{repo_api}/pulls",
                headers=gh_headers,
                json={
                    "title": f"🧠 Grok Improvement: {goal[:55]}",
                    "head": branch_name,
                    "base": "main",
                    "body": f"### Proposed by Grok Background Supervisor\n\n{pr_summary}\n\n*Review the diff below and tap Merge pull request only if you approve.*",
                    "draft": True,
                },
            )
            if pr_resp.status_code not in (200, 201):
                return f"❌ Failed to open Pull Request (HTTP {pr_resp.status_code}): {pr_resp.text[:200]}"

            pr_url = pr_resp.json().get("html_url", "")
            return (
                f"✅ GROK DRAFT PULL REQUEST CREATED!\n\n"
                f"{pr_summary}\n\n"
                f"Review & Merge on GitHub:\n{pr_url}"
            )
    except Exception as e:
        return f"❌ Error creating Grok Pull Request: {repr(e)}"

async def close_all_positions() -> str:
    try:
        for order in info.open_orders(MAIN_ADDRESS):
            exchange.cancel(order["coin"], order["oid"])
        closed = []
        for item in info.user_state(MAIN_ADDRESS).get("assetPositions", []):
            pos = item.get("position", {})
            if float(pos.get("szi", 0)) != 0:
                exchange.market_close(pos["coin"])
                closed.append(pos["coin"])
        return f"🚨 Emergency Close-All executed!\nClosed: {', '.join(closed)}" if closed else "🚨 No open positions found (all open orders cleared)."
    except Exception as e:
        return f"❌ Error during Close-All: {str(e)}"

async def handle_inline_callback(cb: dict):
    global GROK_CHAT_ACTIVE, GROK_CHAT_HISTORY
    cb_id = cb["id"]
    data = cb.get("data", "")
    msg = cb.get("message", {})
    message_id = msg.get("message_id")

    await answer_callback(cb_id)

    if data.startswith("lev_coin_"):
        coin = data.replace("lev_coin_", "")
        current = f"{LEVERAGE_SETTINGS[coin]}x" if coin in LEVERAGE_SETTINGS else "Exchange Default"
        if message_id:
            await edit_telegram_message(
                message_id,
                f"⚙️ {coin} LEVERAGE\nCurrent: {current}\n\nSelect leverage for {coin}:",
                reply_markup=build_leverage_value_kb(coin),
            )
    elif data.startswith("lev_set_"):
        parts = data.split("_")
        coin, lev = parts[2], int(parts[3])
        LEVERAGE_SETTINGS[coin] = lev
        try:
            exchange.update_leverage(lev, coin, is_cross=True)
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
        LEVERAGE_SETTINGS.pop(coin, None)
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
        GROK_CHAT_ACTIVE = True
        await send_telegram(
            "💬 GROK AI CHAT ACTIVE\n"
            "Send any message or question below (or use /grok <question>). I have your live Hyperliquid equity, open positions, paused coins, recent fills, AND your live repository code (`main.py` & `requirements.txt`) loaded as context.\n"
            "Tap ❌ Exit Grok Chat or any menu button to return to normal mode.",
            reply_markup=GROK_CHAT_INLINE_KB,
        )
    elif data == "grok_chat_clear":
        GROK_CHAT_HISTORY = []
        await send_telegram("🧹 Grok chat memory cleared. Ask your next question:", reply_markup=GROK_CHAT_INLINE_KB)
    elif data == "grok_chat_exit":
        GROK_CHAT_ACTIVE = False
        await send_telegram("✅ Exited Grok AI Chat mode. Normal bot commands restored.")
    elif data == "audit_build_pr":
        goal = f"Implement recommendations from latest audit: {LAST_AUDIT_SUMMARY[:180]}" if LAST_AUDIT_SUMMARY else "Optimise execution safety, logging, and risk controls"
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
                build_status_report(f"📊 LIVE BOT STATUS (Refreshed {datetime.now(UK_TZ).strftime('%H:%M:%S')})"),
                reply_markup=STATUS_INLINE_KB,
            )
    elif data == "status_close_worst":
        await send_telegram(await close_worst_position(), reply_markup=STATUS_INLINE_KB)

async def handle_telegram_command(text: str):
    global BOT_PAUSED, OVERRIDE_USD_AMOUNT, GROK_CHAT_ACTIVE, GROK_CHAT_HISTORY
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
    if GROK_CHAT_ACTIVE and not is_command:
        await run_grok_chat_turn(raw)
        return

    if cmd != "/grok":
        GROK_CHAT_ACTIVE = False

    if cmd == "/grok":
        if len(parts) > 1:
            GROK_CHAT_ACTIVE = True
            await run_grok_chat_turn(" ".join(raw.split()[1:]))
        else:
            GROK_CHAT_ACTIVE = True
            await send_telegram(
                "💬 GROK AI CHAT ACTIVE\n"
                "Ask me anything about your bot code, positions, strategies, or general topics (or type /grok <question>).\n"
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
        BOT_PAUSED = True
        await send_telegram("⏸ Bot PAUSED. New entries blocked; exits & native TP/SL remain active.")
    elif cmd == "/resume":
        BOT_PAUSED = False
        await send_telegram("🟢 Bot RESUMED. Ready for new TradingView signals.")
    elif cmd == "/unblock":
        if len(parts) < 2:
            await send_telegram(f"Blocked coins: {', '.join(sorted(BLOCKED_COINS)) or 'None'}\nUsage: /unblock ZEC or /unblock all")
        elif parts[1] == "all":
            BLOCKED_COINS.clear()
            await send_telegram("✅ Cleared all blocked coins.")
        else:
            c = parts[1].upper()
            BLOCKED_COINS.discard(c)
            await send_telegram(f"✅ Unblocked {c}. Active blocked list: {', '.join(sorted(BLOCKED_COINS)) or 'None'}")
    elif cmd == "/closeall":
        await send_telegram(await close_all_positions())
    elif cmd == "/size":
        if len(parts) < 2:
            await send_telegram("Usage: /size 20  or  /size default")
        elif parts[1] in ("default", "reset", "off"):
            OVERRIDE_USD_AMOUNT = None
            await send_telegram("✅ Trade size reset to TradingView JSON default.")
        else:
            try:
                val = float(parts[1])
                if val < 10.5:
                    await send_telegram("⚠️ Minimum Hyperliquid order size is $10.50.")
                else:
                    OVERRIDE_USD_AMOUNT = val
                    await send_telegram(f"✅ Live trade size updated to ${OVERRIDE_USD_AMOUNT:.2f}.")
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
            LEVERAGE_SETTINGS.clear()
            await send_telegram("🧹 Cleared all custom leverage overrides.")
        elif len(parts) >= 3:
            coin = parts[1].upper()
            ACTIVE_ALERT_COINS[coin] = time.time()
            if parts[2] == "clear":
                LEVERAGE_SETTINGS.pop(coin, None)
                await send_telegram(f"🧹 Cleared leverage override for {coin}.")
            else:
                try:
                    lev = int(parts[2])
                    LEVERAGE_SETTINGS[coin] = lev
                    res = exchange.update_leverage(lev, coin, is_cross=True)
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
            "• 💬 Ask Grok AI (/grok) — Chat live with Grok in Telegram\n"
            "• 🧠 Grok Audit (/audit) — AI log, code & PnL review + action buttons\n"
            "• 🤖 Fleet Health Check (/fleet) — Multi-bot Render summary\n"
            "• /unblock <COIN|all> — Re-enable a paused coin\n"
            "• /propose_pr <goal> — Draft a GitHub PR for your review\n"
            "• /size 20 | /size default"
        )

async def telegram_polling_loop():
    global LAST_UPDATE_ID
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    while True:
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                resp = await client.get(
                    tg_url("getUpdates"),
                    params={
                        "offset": LAST_UPDATE_ID + 1,
                        "timeout": 25,
                        "allowed_updates": json.dumps(["message", "callback_query"]),
                    },
                )
                for upd in resp.json().get("result", []):
                    LAST_UPDATE_ID = upd["update_id"]
                    if "callback_query" in upd:
                        cb = upd["callback_query"]
                        if str(cb.get("message", {}).get("chat", {}).get("id", "")) == str(TELEGRAM_CHAT_ID):
                            await handle_inline_callback(cb)
                    elif "message" in upd:
                        msg = upd["message"]
                        if str(msg.get("chat", {}).get("id", "")) == str(TELEGRAM_CHAT_ID) and msg.get("text"):
                            await handle_telegram_command(msg["text"])
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError):
            await asyncio.sleep(1)
        except Exception as e:
            print("Telegram polling error:", repr(e))
            await asyncio.sleep(5)

async def daily_watchdog_loop():
    last_sent_day = None
    last_weekly_audit_day = None
    while True:
        try:
            now_uk = datetime.now(UK_TZ)
            if now_uk.hour == 8 and last_sent_day != now_uk.date():
                last_sent_day = now_uk.date()
                await send_telegram(build_status_report("☀️ 08:00 UK DAILY BOT & PNL WATCHDOG"), reply_markup=STATUS_INLINE_KB)

            if now_uk.weekday() == 6 and now_uk.hour == 19 and last_weekly_audit_day != now_uk.date() and XAI_API_KEY:
                last_weekly_audit_day = now_uk.date()
                await send_telegram(await run_grok_audit(), reply_markup=AUDIT_INLINE_KB)
        except Exception as e:
            print("Watchdog error:", repr(e))
        await asyncio.sleep(60)

@app.on_event("startup")
async def start_background_services():
    asyncio.create_task(telegram_polling_loop())
    asyncio.create_task(daily_watchdog_loop())

async def execute_trade_task(data: dict):
    try:
        coin = data["coin"].upper()
        ACTIVE_ALERT_COINS[coin] = time.time()
        position = data["position"].lower()
        usd_amount = OVERRIDE_USD_AMOUNT if OVERRIDE_USD_AMOUNT is not None else float(data["usd_amount"])
        tp_percent = float(data.get("tp_percent", 0))
        sl_percent = float(data.get("sl_percent", 0))

        if position == "flat":
            cancel_open_orders_for_coin(coin)
            result = exchange.market_close(coin)
            await send_telegram(f"✅ CLOSED {coin} & cleared orders\nStatus: {result.get('status', 'ok') if isinstance(result, dict) else 'ok'}")
            return

        if BOT_PAUSED:
            await send_telegram(f"⏸ Ignored {position.upper()} {coin} entry because bot is PAUSED.")
            return

        if coin in BLOCKED_COINS:
            await send_telegram(f"⏸ Ignored {position.upper()} {coin} entry because {coin} is in BLOCKED_COINS. Send /unblock {coin} to re-enable.")
            return

        cancel_open_orders_for_coin(coin)
        exchange.market_close(coin)

        lev_note = "Default"
        if coin in LEVERAGE_SETTINGS:
            target_lev = LEVERAGE_SETTINGS[coin]
            exchange.update_leverage(target_lev, coin, is_cross=True)
            lev_note = f"{target_lev}x (Cross)"

        live_price = float(info.all_mids()[coin])
        decimals = get_coin_decimals(coin)
        size = round(usd_amount / live_price, decimals)
        if size * live_price < 10.2:
            size = round(10.5 / live_price, decimals)

        is_buy = (position == "long")
        result = exchange.market_open(coin, is_buy, size, None, 0.01)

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
            tp_res = exchange.order(coin, not is_buy, size, tp_lim, {"trigger": {"triggerPx": tp_trig, "isMarket": True, "tpsl": "tp"}}, reduce_only=True)
            tp_text = f"${tp_trig} (+{tp_percent}%) -> {tp_res.get('response', {}).get('data', {}).get('statuses', [tp_res])[0]}"

        if sl_percent > 0:
            raw_sl = entry_price * (1 - sl_percent / 100) if is_buy else entry_price * (1 + sl_percent / 100)
            sl_trig = round_hl_price(raw_sl, decimals)
            sl_lim = round_hl_price(sl_trig * (0.95 if is_buy else 1.05), decimals)
            sl_res = exchange.order(coin, not is_buy, size, sl_lim, {"trigger": {"triggerPx": sl_trig, "isMarket": True, "tpsl": "sl"}}, reduce_only=True)
            sl_text = f"${sl_trig} (-{sl_percent}%) -> {sl_res.get('response', {}).get('data', {}).get('statuses', [sl_res])[0]}"

        await send_telegram(
            f"🚀 OPENED {position.upper()} {coin}\n"
            f"Size: {size} {coin} (~${usd_amount:.2f}) | Leverage: {lev_note}\n"
            f"Fill Price: ${entry_price}\n"
            f"🎯 Native TP: {tp_text}\n"
            f"🛑 Native SL: {sl_text}"
        )
    except Exception as e:
        await send_telegram(f"❌ BOT ERROR on {data.get('coin', 'UNKNOWN')}: {str(e)}")

@app.get("/")
def health_check():
    state = info.user_state(MAIN_ADDRESS)
    equity = float(state.get("marginSummary", {}).get("accountValue", 0))
    return {
        "status": "Bot is awake and running with Grok Supervisor, Native TP/SL & Telegram Command Centre",
        "paused": BOT_PAUSED,
        "live_alert_coins": get_live_alert_coins(),
        "blocked_coins": sorted(BLOCKED_COINS),
        "leverage_settings": LEVERAGE_SETTINGS,
        "equity_usd": equity,
        "override_usd_amount": OVERRIDE_USD_AMOUNT,
        "api_days_remaining": get_days_until_expiry(),
        "grok_supervisor_enabled": bool(XAI_API_KEY),
    }

@app.post("/webhook")
async def tradingview_webhook(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()
    if data.get("secret") != SECRET_PASSPHRASE:
        background_tasks.add_task(send_telegram, "⚠️ Blocked unauthorized webhook attempt.")
        raise HTTPException(status_code=401, detail="Invalid secret")

    coin = str(data.get("coin", "")).upper().strip()
    if coin:
        ACTIVE_ALERT_COINS[coin] = time.time()
    position = str(data.get("position", "")).lower()
    now = time.time()
    key = (coin, position)

    last_seen = RECENT_WEBHOOKS.get(key, 0.0)
    if coin and position and (now - last_seen) < DUPLICATE_COOLDOWN_SECONDS:
        print(f"Ignored duplicate webhook for {coin} ({position}) within {DUPLICATE_COOLDOWN_SECONDS}s")
        return {"status": "duplicate_ignored"}

    RECENT_WEBHOOKS[key] = now
    background_tasks.add_task(execute_trade_task, data)
    return {"status": "received"}
