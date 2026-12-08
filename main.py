import os
import httpx
from fastapi import FastAPI, Request, HTTPException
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


@app.get("/")
def health_check():
    return {"status": "Bot is awake and running with Telegram"}


@app.post("/webhook")
async def tradingview_webhook(request: Request):
    data = {}
    try:
        data = await request.json()

        if data.get("secret") != SECRET_PASSPHRASE:
            await send_telegram("⚠️ Blocked unauthorized webhook attempt (invalid secret).")
            raise HTTPException(status_code=401, detail="Invalid secret")

        coin = data["coin"].upper()
        position = data["position"].lower()
        usd_amount = float(data["usd_amount"])

        # 1. Close position when TradingView goes flat (TP or SL hit)
        if position == "flat":
            result = exchange.market_close(coin)
            status_text = result.get("status", "ok") if isinstance(result, dict) else "ok"
            await send_telegram(f"✅ CLOSED {coin} position\nHyperliquid status: {status_text}")
            return {"status": "closed", "result": result}

        # 2. Calculate $12 coin size and open Long or Short
        all_mids = info.all_mids()
        live_price = float(all_mids[coin])
        decimals = get_coin_decimals(coin)
        size = round(usd_amount / live_price, decimals)

        if size * live_price < 10.2:
            size = round(10.5 / live_price, decimals)

        exchange.market_close(coin)
        is_buy = (position == "long")
        result = exchange.market_open(coin, is_buy, size, None, 0.01)

        msg = (
            f"🚀 OPENED {position.upper()} {coin}\n"
            f"Size: {size} {coin} (~${usd_amount})\n"
            f"Price: ${live_price}"
        )
        print(msg)
        await send_telegram(msg)
        return {"status": "executed", "size": size, "result": result}

    except HTTPException:
        raise
    except Exception as e:
        err_msg = f"❌ BOT ERROR on {data.get('coin', 'UNKNOWN')}: {str(e)}"
        print(err_msg)
        await send_telegram(err_msg)
        raise HTTPException(status_code=500, detail=str(e))
