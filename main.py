import os
import asyncio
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

USE_TESTNET = os.environ.get("USE_TESTNET", "true").lower() == "true"
BASE_URL = constants.TESTNET_API_URL if USE_TESTNET else constants.MAINNET_API_URL

api_wallet = Account.from_key(API_PRIVATE_KEY)
info = Info(BASE_URL, skip_ws=True)
exchange = Exchange(api_wallet, BASE_URL, account_address=MAIN_ADDRESS)

BOT_PAUSED = False
OVERRIDE_USD_AMOUNT: float | None = None
LAST_UPDATE_ID = 0
UK_TZ = ZoneInfo("Europe/London")

MAIN_MENU_KEYBOARD = {
    "keyboard": [
        [{"text": "📊 Status"}, {"text": "📈 History"}],
        [{"text": "⏸ Pause"}, {"text": "▶️ Resume"}],
        [{"text": "📅 Report"}, {"text": "🚨 Close All"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


def telegram_api_url(method: str) -> str:
    return "https://" + "api.telegram.org/bot" + f"{TELEGRAM_BOT_TOKEN}/{method}"


async def send_telegram(message: str, include_menu: bool = True):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message}
    if include_menu:
        payload["reply_markup"] = MAIN_MENU_KEYBOARD
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(telegram_api_url("sendMessage"), json=payload)
    except Exception as e:
        print("Telegram send error:", e)


def get_coin_decimals(coin: str) -> int:
    meta = info.meta()
    for asset in meta["universe"]:
        if asset["name"] == coin:
            return asset["szDecimals"]
    return 1


def round_hl_price(price: float, sz_decimals: int) -> float:
    max_decimals = max(0, 6 - sz_decimals)
    return round(float(f"{price:.5g}"), max_decimals)


def cancel_open_orders_for_coin(coin: str):
    try:
        open_orders = info.open_orders(MAIN_ADDRESS)
        for order in open_orders:
            if order.get("coin") == coin:
                exchange.cancel(coin, order["oid"])
    except Exception as e:
        print(f"Error cancelling open orders for {coin}:", e)


def get_days_until_expiry() -> int:
    try:
        expiry = date.fromisoformat(API_EXPIRY_STR)
        return (expiry - datetime.now(UK_TZ).date()).days
    except Exception:
        return -1


def build_status_report(title: str = "📊 BOT STATUS REPORT") -> str:
    state = info.user_state(MAIN_ADDRESS)
    margin = state.get("marginSummary", {})
    equity = float(margin.get("accountValue", 0))
    withdrawable = float(state.get("withdrawable", 0))

    positions_lines = []
    for item in state.get("assetPositions", []):
        pos = item.get("position", {})
        szi = float(pos.get("szi", 0))
        if szi != 0:
            coin = pos.get("coin", "?")
            side = "LONG" if szi > 0 else "SHORT"
            entry_px = float(pos.get("entryPx", 0))
            upnl = float(pos.get("unrealizedPnl", 0))
            positions_lines.append(f"• {coin} {side}: {abs(szi)} @ ${entry_px} (uPnL: ${upnl:+.2f})")

    pos_text = "\n".join(positions_lines) if positions_lines else "• No open positions"
    days_left = get_days_until_expiry()
    expiry_line = f"{days_left} days left ({API_EXPIRY_STR})" if days_left >= 0 else "Unknown"
    if 0 <= days_left <= 7:
        expiry_line += " ⚠️ RENEW SOON!"

    mode_text = "⏸ PAUSED" if BOT_PAUSED else "🟢 ACTIVE"
    net_text = "Testnet" if USE_TESTNET else "Mainnet"
    size_text = f"${OVERRIDE_USD_AMOUNT:.2f} (Telegram override)" if OVERRIDE_USD_AMOUNT else "TradingView JSON default"

    return (
        f"{title}\n"
        f"State: {mode_text} ({net_text})\n"
        f"Trade Size: {size_text}\n"
        f"Account Equity: ${equity:.2f}\n"
        f"Available Margin: ${withdrawable:.2f}\n\n"
        f"Open Positions:\n{pos_text}\n\n"
        f"🔑 API Key Expiry: {expiry_line}"
    )


def build_history_report() -> str:
    fills = info.user_fills(MAIN_ADDRESS)
    if not fills:
        return "📈 RECENT TRADE HISTORY\nNo completed fills found yet."

    recent = fills[:10]
    lines = []
    total_pnl = 0.0
    wins = 0
    closed_count = 0

    for f in recent:
        coin = f.get("coin", "?")
        side = "BUY" if f.get("side") == "B" else "SELL"
        sz = float(f.get("sz", 0))
        px = float(f.get("px", 0))
        pnl = float(f.get("closedPnl", 0))
        fee = float(f.get("fee", 0))
        net = pnl - fee

        if pnl != 0:
            closed_count += 1
            total_pnl += net
            if net > 0:
                wins += 1
            lines.append(f"• {coin} {side} {sz} @ ${px} | Net PnL: ${net:+.2f}")
        else:
            lines.append(f"• {coin} {side} {sz} @ ${px} (Entry, fee: -${fee:.2f})")

    win_rate = f"{(wins / closed_count * 100):.0f}%" if closed_count > 0 else "N/A"
    return (
        f"📈 LAST {len(recent)} FILLS\n"
        f"Realised Net PnL (shown): ${total_pnl:+.2f} | Win Rate: {win_rate}\n\n"
        + "\n".join(lines)
    )


async def close_all_positions() -> str:
    try:
        open_orders = info.open_orders(MAIN_ADDRESS)
        for order in open_orders:
            exchange.cancel(order["coin"], order["oid"])

        state = info.user_state(MAIN_ADDRESS)
        closed_coins = []
        for item in state.get("assetPositions", []):
            pos = item.get("position", {})
            if float(pos.get("szi", 0)) != 0:
                coin = pos["coin"]
                exchange.market_close(coin)
                closed_coins.append(coin)

        if not closed_coins:
            return "🚨 Emergency Close-All: No open positions found (all open orders cleared)."
        return f"🚨 Emergency Close-All executed!\nClosed: {', '.join(closed_coins)}"
    except Exception as e:
        return f"❌ Error during Close-All: {str(e)}"


async def handle_telegram_command(text: str):
    global BOT_PAUSED, OVERRIDE_USD_AMOUNT
    raw = text.strip()
    parts = raw.split()
    cmd = parts[0].lower()

    button_map = {
        "📊 status": "/status",
        "📈 history": "/history",
        "⏸ pause": "/pause",
        "▶️ resume": "/resume",
        "📅 report": "/report",
        "🚨 close all": "/closeall",
    }
    cmd = button_map.get(raw.lower(), cmd)

    if cmd == "/status":
        await send_telegram(build_status_report("📊 LIVE BOT STATUS"))
    elif cmd == "/history":
        await send_telegram(build_history_report())
    elif cmd == "/report":
        await send_telegram(build_status_report("📅 08:00 UK ACCOUNT SUMMARY"))
    elif cmd == "/pause":
        BOT_PAUSED = True
        await send_telegram("⏸ Bot PAUSED. New entries are blocked; exits and native TP/SL remain active.")
    elif cmd == "/resume":
        BOT_PAUSED = False
        await send_telegram("🟢 Bot RESUMED. Ready for new TradingView signals.")
    elif cmd == "/closeall":
        res = await close_all_positions()
        await send_telegram(res)
    elif cmd == "/size":
        if len(parts) < 2:
            curr = f"${OVERRIDE_USD_AMOUNT:.2f}" if OVERRIDE_USD_AMOUNT else "TradingView JSON default"
            await send_telegram(f"Current trade size: {curr}\nUsage: /size 20  or  /size default")
        elif parts[1].lower() in ("default", "reset", "off"):
            OVERRIDE_USD_AMOUNT = None
            await send_telegram("✅ Trade size reset to TradingView JSON default.")
        else:
            try:
                val = float(parts[1])
                if val < 10.5:
                    await send_telegram("⚠️ Minimum Hyperliquid order size is $10.50.")
                else:
                    OVERRIDE_USD_AMOUNT = val
                    await send_telegram(f"✅ Live trade size updated to ${OVERRIDE_USD_AMOUNT:.2f} for all incoming alerts.")
            except ValueError:
                await send_telegram("⚠️ Invalid number. Example: /size 20")
    elif cmd == "/leverage":
        if len(parts) < 3:
            await send_telegram("Usage: /leverage LINK 3")
        else:
            coin = parts[1].upper()
            try:
                lev = int(parts[2])
                res = exchange.update_leverage(lev, coin, is_cross=True)
                status_str = res.get("status", "ok") if isinstance(res, dict) else "ok"
                await send_telegram(f"⚙️ Updated {coin} leverage to {lev}x (Cross)\nResponse: {status_str}")
            except Exception as e:
                await send_telegram(f"❌ Failed to update leverage for {coin}: {str(e)}")
    elif cmd in ("/start", "/help"):
        await send_telegram(
            "🤖 Webberiski Command Centre Ready!\n\n"
            "Tap a button below or type:\n"
            "/size 20 — Change USD trade size live\n"
            "/size default — Use TradingView JSON size\n"
            "/leverage LINK 3 — Change coin leverage\n"
            "/history — View last 10 fills & PnL\n"
            "/status — Equity, positions & API days left"
        )


async def telegram_polling_loop():
    global LAST_UPDATE_ID
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    while True:
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                resp = await client.get(
                    telegram_api_url("getUpdates"),
                    params={"offset": LAST_UPDATE_ID + 1, "timeout": 25},
                )
                data = resp.json()
                for update in data.get("result", []):
