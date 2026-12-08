import os
from fastapi import FastAPI, Request, HTTPException
from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants

app = FastAPI()

SECRET_PASSPHRASE = os.environ["WEBHOOK_SECRET"]
MAIN_ADDRESS = os.environ["HL_MAIN_ADDRESS"]
API_PRIVATE_KEY = os.environ["HL_API_PRIVATE_KEY"]

USE_TESTNET = os.environ.get("USE_TESTNET", "true").lower() == "true"
BASE_URL = constants.TESTNET_API_URL if USE_TESTNET else constants.MAINNET_API_URL

api_wallet = Account.from_key(API_PRIVATE_KEY)
info = Info(BASE_URL, skip_ws=True)
exchange = Exchange(api_wallet, BASE_URL, account_address=MAIN_ADDRESS)

def get_coin_decimals(coin: str) -> int:
    meta = info.meta()
    for asset in meta["universe"]:
        if asset["name"] == coin:
            return asset["szDecimals"]
    return 1

@app.get("/")
def health_check():
    return {"status": "Bot is awake and running"}

@app.post("/webhook")
async def tradingview_webhook(request: Request):
    data = await request.json()

    if data.get("secret") != SECRET_PASSPHRASE:
        raise HTTPException(status_code=401, detail="Invalid secret")

    coin = data["coin"].upper()           # "LINK"
    position = data["position"].lower()   # "long", "short", or "flat"
    usd_amount = float(data["usd_amount"]) # 12.0

    # 1. If TradingView says strategy is flat (TP, SL, Trailing Stop, or Replaced), close position
    if position == "flat":
        result = exchange.market_close(coin)
        print(f"Closed {coin}:", result)
        return {"status": "closed", "result": result}

    # 2. Fetch live Hyperliquid price and calculate exact $12 coin size
    all_mids = info.all_mids()
    live_price = float(all_mids[coin])
    decimals = get_coin_decimals(coin)
    size = round(usd_amount / live_price, decimals)

    # Safety check: Ensure order stays above Hyperliquid's $10 minimum
    if size * live_price < 10.2:
        size = round(10.5 / live_price, decimals)

    # 3. Close any leftover position first, then open the new Long or Short
    exchange.market_close(coin)
    is_buy = (position == "long")
    result = exchange.market_open(coin, is_buy, size, None, 0.01)

    print(f"Opened {position.upper()} {size} {coin} (~${usd_amount}):", result)
    return {"status": "executed", "size": size, "result": result}
