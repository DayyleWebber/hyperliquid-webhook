import time
import asyncio
from datetime import datetime
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
import config
from hyperliquid_service import (
    get_live_alert_coins,
    get_days_until_expiry,
    build_status_report,
    execute_trade_task,
)
from telegram_ui import (
    STATUS_INLINE_KB,
    AUDIT_INLINE_KB,
    send_telegram,
    telegram_polling_loop,
)
from grok_supervisor import run_grok_audit

app = FastAPI()


async def daily_watchdog_loop():
    last_sent_day = None
    last_weekly_audit_day = None
    while True:
        try:
            now_uk = datetime.now(config.UK_TZ)
            if now_uk.hour == 8 and last_sent_day != now_uk.date():
                last_sent_day = now_uk.date()
                await send_telegram(
                    build_status_report("☀️ 08:00 UK DAILY BOT & PNL WATCHDOG"),
                    reply_markup=STATUS_INLINE_KB,
                )

            if (
                now_uk.weekday() == 6
                and now_uk.hour == 19
                and last_weekly_audit_day != now_uk.date()
                and config.XAI_API_KEY
            ):
                last_weekly_audit_day = now_uk.date()
                await send_telegram(await run_grok_audit(), reply_markup=AUDIT_INLINE_KB)
        except Exception as e:
            print("Watchdog error:", repr(e))
        await asyncio.sleep(60)


@app.on_event("startup")
async def start_background_services():
    try:
        asyncio.create_task(telegram_polling_loop())
        asyncio.create_task(daily_watchdog_loop())
        print("[HEALTH] Startup tasks launched cleanly")
    except Exception as e:
        print("[HEALTH] Startup task launch error:", repr(e))


@app.get("/")
def health_check():
    state = config.info.user_state(config.MAIN_ADDRESS)
    equity = float(state.get("marginSummary", {}).get("accountValue", 0))
    return {
        "status": "Bot is awake and running with Grok Supervisor, Native TP/SL & Telegram Command Centre",
        "paused": config.BOT_PAUSED,
        "live_alert_coins": get_live_alert_coins(),
        "blocked_coins": sorted(config.BLOCKED_COINS),
        "leverage_settings": config.LEVERAGE_SETTINGS,
        "equity_usd": equity,
        "override_usd_amount": config.OVERRIDE_USD_AMOUNT,
        "api_days_remaining": get_days_until_expiry(),
        "grok_supervisor_enabled": bool(config.XAI_API_KEY),
    }


@app.post("/webhook")
async def tradingview_webhook(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()
    if data.get("secret") != config.SECRET_PASSPHRASE:
        background_tasks.add_task(send_telegram, "⚠️ Blocked unauthorized webhook attempt.")
        raise HTTPException(status_code=401, detail="Invalid secret")

    coin = str(data.get("coin", "")).upper().strip()
    if coin:
        config.ACTIVE_ALERT_COINS[coin] = time.time()
    position = str(data.get("position", "")).lower()
    now = time.time()
    key = (coin, position)

    last_seen = config.RECENT_WEBHOOKS.get(key, 0.0)
    if coin and position and (now - last_seen) < config.DUPLICATE_COOLDOWN_SECONDS:
        print(f"Ignored duplicate webhook for {coin} ({position}) within {config.DUPLICATE_COOLDOWN_SECONDS}s")
        return {"status": "duplicate_ignored"}

    config.RECENT_WEBHOOKS[key] = now
    background_tasks.add_task(execute_trade_task, data, send_telegram)
    return {"status": "received"}
