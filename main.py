import os
import time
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

USE_TESTNET = os.environ.get("USE_TESTNET", "true").lower() == "true"
BASE_URL = constants.TESTNET_API_URL if USE_TESTNET else constants.MAINNET_API_URL

api_wallet = Account.from_key(API_PRIVATE_KEY)
info = Info(BASE_URL, skip_ws=True)
exchange = Exchange(api_wallet, BASE_URL, account_address=MAIN_ADDRESS)

BOT_PAUSED = False
OVERRIDE_USD_AMOUNT: float | None = None
LAST_UPDATE_ID = 0
UK_TZ = ZoneInfo("Europe/London")

# Duplicate webhook guard: tracks (coin, position) -> unix timestamp
RECENT_WEBHOOKS: dict[tuple[str, str], float] = {}
DUPLICATE_COOLDOWN_SECONDS = 15.0

MAIN_MENU = {
    "keyboard": [
        [{"text": "📊 Status"}, {"text": "📈 History"}],
        [{"text": "⏸ Pause"}, {"text": "▶️ Resume"}],
        [{"text": "📅 Report"}, {"text": "📰 News"}],
        [{"text": "🚨 Close All"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

NEWS_FEEDS = [
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
]

WATCH_KEYWORDS = (
    "link", "chainlink", "bnb", "binance", "zec", "zcash",
    "bitcoin", "btc", "eth", "ethereum", "fed", "sec", "etf", "cpi", "hack", "exploit"
)

def tg_url(method: str) -> str:
    return "https://" + "api.telegram.org/bot" + f"{TELEGRAM_BOT_TOKEN}/{method}"

async def send_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "reply_markup": MAIN_MENU}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(tg_url("sendMessage"), json=payload)
    except Exception as e:
        print("Telegram send error:", repr(e))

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

    return (
        f"{title}\nState: {mode} ({net})\nTrade Size: {size_txt}\n"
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
                    if any(kw in key for kw in WATCH_KEYWORDS):
                        priority_items.append(entry)
                    else:
                        general_items.append(entry)
            except Exception as e:
                print(f"News feed error ({source_name}):", repr(e))

    selected = (priority_items + general_items)[:8]
    if not selected:
        return "📰 CRYPTO NEWS DIGEST\nUnable to fetch headlines right now. Try again shortly."

    return (
        "📰 CRYPTO NEWS DIGEST\n"
        "(Prioritising LINK, BNB, ZEC & Major Market Movers)\n\n"
        + "\n".join(selected)
    )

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

async def handle_telegram_command(text: str):
    global BOT_PAUSED, OVERRIDE_USD_AMOUNT
    raw = text.strip()
    parts = raw.split()
    bmap = {
        "📊 status": "/status",
        "📈 history": "/history",
        "⏸ pause": "/pause",
        "▶️ resume": "/resume",
        "📅 report": "/report",
        "📰 news": "/news",
        "🚨 close all": "/closeall",
    }
    cmd = bmap.get(raw.lower(), parts[0].lower())

    if cmd == "/status":
        await send_telegram(build_status_report("📊 LIVE BOT STATUS"))
    elif cmd == "/history":
        await send_telegram(build_history_report())
    elif cmd == "/report":
        await send_telegram(build_status_report("📅 08:00 UK ACCOUNT SUMMARY"))
    elif cmd == "/news":
        await send_telegram(await build_news_report())
    elif cmd == "/pause":
        BOT_PAUSED = True
        await send_telegram("⏸ Bot PAUSED. New entries blocked; exits & native TP/SL remain active.")
    elif cmd == "/resume":
        BOT_PAUSED = False
        await send_telegram("🟢 Bot RESUMED. Ready for new TradingView signals.")
    elif cmd == "/closeall":
        await send_telegram(await close_all_positions())
    elif cmd == "/size":
        if len(parts) < 2:
            await send_telegram("Usage: /size 20  or  /size default")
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
                    await send_telegram(f"✅ Live trade size updated to ${OVERRIDE_USD_AMOUNT:.2f}.")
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
                await send_telegram(f"⚙️ Updated {coin} leverage to {lev}x (Cross)\nStatus: {res.get('status', 'ok') if isinstance(res, dict) else 'ok'}")
            except Exception as e:
                await send_telegram(f"❌ Failed to update leverage: {str(e)}")
    elif cmd in ("/start", "/help"):
        await send_telegram("🤖 Webberiski Command Centre Ready!\nTap a button below or type:\n/size 20 | /size default\n/leverage LINK 3\n/history | /news | /status")

async def telegram_polling_loop():
    global LAST_UPDATE_ID
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    while True:
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                resp = await client.get(tg_url("getUpdates"), params={"offset": LAST_UPDATE_ID + 1, "timeout": 25})
                for upd in resp.json().get("result", []):
                    LAST_UPDATE_ID = upd["update_id"]
                    msg = upd.get("message", {})
                    if str(msg.get("chat", {}).get("id", "")) == str(TELEGRAM_CHAT_ID) and msg.get("text"):
                        await handle_telegram_command(msg["text"])
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError):
            # Normal long-poll idle timeout; reconnect cleanly without noisy logs
            await asyncio.sleep(1)
        except Exception as e:
            print("Telegram polling error:", repr(e))
            await asyncio.sleep(5)

async def daily_watchdog_loop():
    last_sent_day = None
    while True:
        try:
            now_uk = datetime.now(UK_TZ)
            if now_uk.hour == 8 and last_sent_day != now_uk.date():
                last_sent_day = now_uk.date()
                await send_telegram(build_status_report("☀️ 08:00 UK DAILY BOT & PNL WATCHDOG"))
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

        cancel_open_orders_for_coin(coin)
        exchange.market_close(coin)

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
            f"Size: {size} {coin} (~${usd_amount:.2f})\n"
            f"Fill Price: ${entry_price}\n"
            f"🎯 Native TP: {tp_text}\n"
            f"🛑 Native SL: {sl_text}"
        )
    except Exception as e:
        await send_telegram(f"❌ BOT ERROR on {data.get('coin', 'UNKNOWN')}: {str(e)}")

@app.get("/")
def health_check():
    return {
        "status": "Bot is awake and running with Native TP/SL, Duplicate Guard & Telegram Command Centre",
        "paused": BOT_PAUSED,
        "override_usd_amount": OVERRIDE_USD_AMOUNT,
        "api_days_remaining": get_days_until_expiry(),
    }

@app.post("/webhook")
async def tradingview_webhook(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()
    if data.get("secret") != SECRET_PASSPHRASE:
        background_tasks.add_task(send_telegram, "⚠️ Blocked unauthorized webhook attempt.")
        raise HTTPException(status_code=401, detail="Invalid secret")

    coin = str(data.get("coin", "")).upper()
    position = str(data.get("position", "")).lower()
    now = time.time()
    key = (coin, position)

    # Ignore identical coin+position retries arriving within 15 seconds
    last_seen = RECENT_WEBHOOKS.get(key, 0.0)
    if coin and position and (now - last_seen) < DUPLICATE_COOLDOWN_SECONDS:
        print(f"Ignored duplicate webhook for {coin} ({position}) within {DUPLICATE_COOLDOWN_SECONDS}s")
        return {"status": "duplicate_ignored"}

    RECENT_WEBHOOKS[key] = now
    background_tasks.add_task(execute_trade_task, data)
    return {"status": "received"}
