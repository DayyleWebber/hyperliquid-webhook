import time
import asyncio
from datetime import datetime
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
import config
from hyperliquid_service import (
    health_payload,
    account_payload,
    execute_trade_task,
    next_unauthorized_webhook_alert,
    build_compact_status,
)
from telegram_ui import (
    STATUS_INLINE_KB,
    AUDIT_INLINE_KB,
    send_telegram,
    telegram_polling_loop,
    schedule_grok,
    grok_is_busy,
    close_tg_client,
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
                report = await asyncio.to_thread(
                    build_compact_status,
                    "☀️ 08:00 UK DAILY BOT & PNL WATCHDOG",
                    True,
                )
                await send_telegram(report, reply_markup=STATUS_INLINE_KB)

            if (
                now_uk.weekday() == 6
                and now_uk.hour == 19
                and last_weekly_audit_day != now_uk.date()
                and config.XAI_API_KEY
                and not grok_is_busy()
            ):
                async def _weekly_audit():
                    await send_telegram(await run_grok_audit(), reply_markup=AUDIT_INLINE_KB)

                started = await schedule_grok("⏳ Working… weekly Grok audit.", _weekly_audit)
                if started:
                    last_weekly_audit_day = now_uk.date()
        except Exception as e:
            print("Watchdog error:", repr(e))
        await asyncio.sleep(60)


@app.on_event("startup")
async def start_background_services():
    asyncio.create_task(telegram_polling_loop())
    asyncio.create_task(daily_watchdog_loop())


@app.on_event("shutdown")
async def stop_background_services():
    await close_tg_client()


@app.get("/")
def health_check():
    return health_payload()


@app.get("/account")
async def account_detail():
    return await asyncio.to_thread(account_payload)


@app.post("/webhook")
async def tradingview_webhook(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()
    if data.get("secret") != config.SECRET_PASSPHRASE:
        alert = next_unauthorized_webhook_alert()
        if alert:
            background_tasks.add_task(send_telegram, alert)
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
