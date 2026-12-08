import os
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

USE_TESTNET = os.environ.get("USE_TESTNET", "true").lower() == "true"
BASE_URL = constants.TESTNET_API_URL if USE_TESTNET else constants.MAINNET_API_URL

api_wallet = Account.from_key(API_PRIVATE_KEY)
info = Info(BASE_URL, skip_ws=True)
exchange = Exchange(api_wallet, BASE_URL, account_address=MAIN_ADDRESS)


async def send_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = "https://" + "api.telegram.org/bot" + f"{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": message})
    except Exception as e:
        print("Telegram error:", e)


def get_coin_decimals(coin: str) -> int:
    meta = info.meta()
    for asset in meta["universe"]:
        if asset["name"] == coin:
            return asset["szDecimals"]
    return 1


def round_hl_price(price: float, sz_decimals: int) -> float:
    """Rounds prices to Hyperliquid's exact tick rules (5 sig figs & max 6 - szDecimals decimals)."""
    max_decimals = max(0, 6 - sz_decimals)
    return round(float(f"{price:.5g}"), max_decimals)


def cancel_open_orders_for_coin(coin: str):
    """Cancels any lingering TP or SL orders on Hyperliquid when a trade closes."""
    try:
        open_orders = info.open_orders(MAIN_ADDRESS)
        for order in open_orders:
            if order.get("coin") == coin:
                exchange.cancel(coin, order["oid"])
    except Exception as e:
        print(f"Error cancelling open orders for {coin}:", e)


async def execute_trade_task(data: dict):
    try:
        coin = data["coin"].upper()
        position = data["position"].lower()
        usd_amount = float(data["usd_amount"])
        tp_percent = float(data.get("tp_percent", 0))
        sl_percent = float(data.get("sl_percent", 0))

        # 1. Close position & clean up leftover TP/SL orders when TradingView goes flat
        if position == "flat":
            cancel_open_orders_for_coin(coin)
            result = exchange.market_close(coin)
            status_text = result.get("status", "ok") if isinstance(result, dict) else "ok"
            await send_telegram(f"✅ CLOSED {coin} & cleared orders\nHyperliquid status: {status_text}")
            return

        # 2. Clean up any existing position/orders and calculate $12 size
        cancel_open_orders_for_coin(coin)
        exchange.market_close(coin)

        all_mids = info.all_mids()
        live_price = float(all_mids[coin])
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

        tp_text = "None"
        sl_text = "None"

        # 3. Place Native Take-Profit with proper tick rounding & slippage bound
        if tp_percent > 0:
            raw_tp = entry_price * (1 + tp_percent / 100) if is_buy else entry_price * (1 - tp_percent / 100)
            tp_trigger = round_hl_price(raw_tp, decimals)
            tp_limit = round_hl_price(tp_trigger * (0.95 if is_buy else 1.05), decimals)
            tp_order_type = {"trigger": {"triggerPx": tp_trigger, "isMarket": True, "tpsl": "tp"}}
            tp_res = exchange.order(
                coin, not is_buy, size, tp_limit, tp_order_type, reduce_only=True
            )
            tp_status = tp_res.get("response", {}).get("data", {}).get("statuses", [tp_res])[0]
            tp_text = f"${tp_trigger} (+{tp_percent}%) -> {tp_status}"

        # 4. Place Native Stop-Loss with proper tick rounding & slippage bound
        if sl_percent > 0:
            raw_sl = entry_price * (1 - sl_percent / 100) if is_buy else entry_price * (1 + sl_percent / 100)
            sl_trigger = round_hl_price(raw_sl, decimals)
            sl_limit = round_hl_price(sl_trigger * (0.95 if is_buy else 1.05), decimals)
            sl_order_type = {"trigger": {"triggerPx": sl_trigger, "isMarket": True, "tpsl": "sl"}}
            sl_res = exchange.order(
                coin, not is_buy, size, sl_limit, sl_order_type, reduce_only=True
            )
            sl_status = sl_res.get("response", {}).get("data", {}).get("statuses", [sl_res])[0]
            sl_text = f"${sl_trigger} (-{sl_percent}%) -> {sl_status}"

        msg = (
            f"🚀 OPENED {position.upper()} {coin}\n"
            f"Size: {size} {coin} (~${usd_amount})\n"
            f"Fill Price: ${entry_price}\n"
            f"🎯 Native TP: {tp_text}\n"
            f"🛑 Native SL: {sl_text}"
        )
        print(msg)
        await send_telegram(msg)

    except Exception as e:
        err_msg = f"❌ BOT ERROR on {data.get('coin', 'UNKNOWN')}: {str(e)}"
        print(err_msg)
        await send_telegram(err_msg)


@app.get("/")
def health_check():
    return {"status": "Bot is awake and running with Native TP/SL"}


@app.post("/webhook")
async def tradingview_webhook(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()

    if data.get("secret") != SECRET_PASSPHRASE:
        background_tasks.add_task(send_telegram, "⚠️ Blocked unauthorized webhook attempt (invalid secret).")
        raise HTTPException(status_code=401, detail="Invalid secret")

    background_tasks.add_task(execute_trade_task, data)
    return {"status": "received"}

