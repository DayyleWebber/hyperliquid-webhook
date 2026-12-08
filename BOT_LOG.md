# WEBBERISKI TRADING BOT — MASTER SETUP & AI HANDOFF LOG 08.12.26

## 1. AI Context Summary (Paste this if starting a new chat)
I am running an automated crypto perpetuals trading bot on Hyperliquid Mainnet using:
- **TradingView:** Pine Script strategy (`WEBBERISKI TRADES 27 Strategy V3`) firing webhooks on `Order fills only` (`Open-ended`). Trades run until TP/SL (`strategy.position_size == 0` on entries). Currently running `LINK` and `BNB`.
- **GitHub:** Private repo `hyperliquid-webhook` containing `requirements.txt` and `main.py`.
- **Render:** Python 3 Web Service (`https://onrender.com`) running `uvicorn main:app --host 0.0.0.0 --port $PORT`.
- **Hyperliquid:** Mainnet perpetuals using a restricted API Wallet (expires 180 days from 8 Dec 2026 -> renew by **6 June 2027**).
- **Telegram:** Two-way command centre with clickable menu buttons (`📊 Status`, `📈 History`, `⏸ Pause`, `▶️ Resume`, `📅 Report`, `🚨 Close All`), live `/size` & `/leverage` overrides, and a 08:00 UK daily watchdog.

---

## 2. Websites & Where to Check Things
- **Hyperliquid Mainnet:** `https://hyperliquid.xyz`
- **Hyperliquid API Wallets:** `https://hyperliquid.xyz` (Renew API wallet every 180 days; copy Main Wallet Public Address from top-right corner, never the agent wallet address).
- **GitHub Repo:** `https://github.com` -> `hyperliquid-webhook` (Private).
- **Render Dashboard:** `https://render.com` -> `webberiski` service. Check **Events** for deploy status and **Logs** for runtime errors.
- **Telegram App:** Message your bot `/start` to bring up the clickable button bar.

---

## 3. Render Environment Variables (Names Only — Keep Secrets Safe)
Ensure these 6 keys exist under Render -> **Environment** -> **Environment Variables**:
- `WEBHOOK_SECRET` = Custom password matching `"secret"` in TradingView JSON
- `HL_MAIN_ADDRESS` = Main Hyperliquid wallet public address (`0x...`)
- `HL_API_PRIVATE_KEY` = Hyperliquid API wallet private key (`0x...`)
- `USE_TESTNET` = `false` (for Mainnet) or `true` (for Testnet)
- `TELEGRAM_BOT_TOKEN` = Token from `@BotFather`
- `TELEGRAM_CHAT_ID` = Numeric ID from `@userinfobot`

---

## 4. TradingView Alert Configuration
- **Webhook URL (Notifications Tab):** `https://onrender.com`
- **Condition:** Strategy name -> **Order fills only** -> **Open-ended**
- **Alert Message JSON:**
```json
{
  "secret": "YOUR_WEBHOOK_SECRET",
  "coin": "LINK",
  "position": "{{strategy.market_position}}",
  "usd_amount": 12,
  "tp_percent": 2.0,
  "sl_percent": 10.0
}
```
*(Change `"coin"` to `"BNB"` for the BNB alert. Always delete and recreate alerts if you edit Pine Script settings.)*

---

## 5. Quick 60-Second Troubleshooting Checklist
1. **Test Server Awake:** Open `https://onrender.com` in a browser -> should show `{"status": "Bot is awake and running with Native TP/SL & Telegram Command Centre"}`.
2. **Test Telegram:** Send `/status` in your Telegram bot chat -> should reply with live USDC equity and open positions.
3. **Check TradingView Alerts:** Confirm alerts show a green **Active** dot and did not expire.
4. **Check Render Logs:** Open Render -> **Logs** to check for any red error lines.
5. **Check API Expiry:** Verify your 180-day Hyperliquid API wallet has not expired (renew by **6 June 2027**).
