import os
import re
import json
import time
import base64
import asyncio
from datetime import datetime
import httpx
import config
from hyperliquid_service import (
    get_live_alert_coins,
    get_coin_decimals,
    build_status_report,
    build_news_report,
    cached_user_fills,
    cached_user_state,
)

_REPO_CACHE_TTL = 7 * 60
_repo_cache: tuple[float, str] | None = None


async def fetch_recent_render_logs(limit: int = 50) -> str:
    if not config.RENDER_API_KEY or not config.RENDER_SERVICE_ID:
        return "Render API credentials not configured."
    headers = {"Authorization": f"Bearer {config.RENDER_API_KEY}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            svc_resp = await client.get(f"https://api.render.com/v1/services/{config.RENDER_SERVICE_ID}", headers=headers)
            if svc_resp.status_code != 200:
                return f"Could not fetch Render service metadata (HTTP {svc_resp.status_code})."
            owner_id = svc_resp.json().get("ownerId", "")
            params = {"ownerId": owner_id, "resource": config.RENDER_SERVICE_ID, "limit": limit, "direction": "backward"}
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
        for fname in config.REPO_FILES:
            if os.path.exists(fname):
                with open(fname, "r", encoding="utf-8") as f:
                    content = f.read()
                parts.append(f"--- {fname} ({len(content.splitlines())} lines) ---\n{content}")
    except Exception as e:
        parts.append(f"Local file read error: {repr(e)}")
    return "\n\n".join(parts)


def clear_repo_cache() -> None:
    global _repo_cache
    _repo_cache = None


def _usable_snapshot(text: str) -> bool:
    return bool(text) and text.lstrip().startswith("--- ")


async def _fetch_github_repo_files() -> str:
    if config.GITHUB_TOKEN:
        gh_headers = {
            "Authorization": f"Bearer {config.GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        repo_api = f"https://api.github.com/repos/{config.GITHUB_REPO}"
        fetched = []
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                for fname in config.REPO_FILES:
                    resp = await client.get(f"{repo_api}/contents/{fname}?ref=main", headers=gh_headers)
                    if resp.status_code == 200:
                        raw_b64 = resp.json().get("content", "")
                        decoded = base64.b64decode(raw_b64).decode("utf-8")
                        fetched.append(f"--- GITHUB {config.GITHUB_REPO}/{fname} ---\n{decoded}")
            if fetched:
                return "\n\n".join(fetched)
        except Exception as e:
            return f"GitHub API read error: {repr(e)}\n\n{get_local_repo_snapshot()}"
    return get_local_repo_snapshot()


async def fetch_github_repo_files() -> str:
    """Repo text for Grok. Prefer the files running on this instance, cached for 7 minutes.

    Auto-deploy is off, so GitHub main can differ from the process that is actually
    trading. Reading the local checkout avoids six GitHub calls on every chat turn.
    Opening a pull request still reads and writes GitHub directly.
    """
    global _repo_cache
    now = time.monotonic()
    if _repo_cache and now - _repo_cache[0] < _REPO_CACHE_TTL:
        return _repo_cache[1]
    local = await asyncio.to_thread(get_local_repo_snapshot)
    if _usable_snapshot(local):
        _repo_cache = (now, local)
        return local
    remote = await _fetch_github_repo_files()
    if _usable_snapshot(remote):
        _repo_cache = (now, remote)
    return remote


def resolve_repo_target_path(raw_filename: str) -> str:
    """Maps a downloadable filename like 'hyperliquid_service.txt' or 'main.py' to its real repo path."""
    base = os.path.basename(raw_filename.strip())
    if base.endswith(".txt") and base[:-4] != "requirements":
        candidate = base[:-4] + ".py"
        if candidate in config.REPO_FILES:
            return candidate
    return base


async def ask_grok(system_prompt: str, user_prompt: str, history: list[dict] | None = None) -> str:
    if not config.XAI_API_KEY:
        return "⚠️ XAI_API_KEY is not set in Render Environment Variables."
    headers = {"Authorization": f"Bearer {config.XAI_API_KEY}", "Content-Type": "application/json"}
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history[-10:])
    messages.append({"role": "user", "content": user_prompt})
    payload = {
        "model": config.XAI_MODEL,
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


async def run_grok_chat_turn(
    user_text: str,
    send_text_fn,
    send_doc_fn,
    chat_kb: dict,
    chat_with_pr_kb: dict,
):
    await send_text_fn("__TYPING__")
    try:
        def _live_context() -> tuple[str, str, str]:
            try:
                status = build_status_report("LIVE BOT CONTEXT")
            except Exception as exc:
                status = f"Live status unavailable ({repr(exc)})"
            try:
                fills = json.dumps(cached_user_fills()[:8])
            except Exception:
                fills = "[]"
            try:
                coins = ", ".join(get_live_alert_coins()) or "none yet"
            except Exception:
                coins = "none yet"
            return status, fills, coins

        live_status, recent_fills, active_coins_str = await asyncio.to_thread(_live_context)

        repo_code = await fetch_github_repo_files()

        sys_prompt = (
            f"You are Grok AI embedded inside the user's Telegram trading command centre for their Hyperliquid bot ({config.GITHUB_REPO}, live alert tickers: {active_coins_str}). "
            "You HAVE direct read access to their live repository modules (`main.py`, `config.py`, `hyperliquid_service.py`, `telegram_ui.py`, `grok_supervisor.py`, `requirements.txt`), live Hyperliquid account state, and recent fills below.\n\n"
            "FILE ATTACHMENT RULE: Whenever the user asks for updated code, a full file, a patch, or a .txt/.py attachment, write a brief 2-4 bullet summary first, and then wrap the COMPLETE updated file inside exact XML tags like:\n"
            '<file name="main.txt">\n...complete updated python code...\n</file>\n'
            "(Use `<module_name>.txt` as the attachment name, e.g., `main.txt`, `hyperliquid_service.txt`, `telegram_ui.txt`, `grok_supervisor.txt`, `config.txt`, or `requirements.txt`, so Telegram previews it cleanly on mobile while our GitHub PR button automatically maps it back to `.py`.) Never truncate code with placeholders.\n\n"
            f"{live_status}\nRECENT FILLS: {recent_fills}\n\n"
            f"REPOSITORY CODE ({config.GITHUB_REPO}):\n{repo_code[:28000]}"
        )
        reply = await ask_grok(sys_prompt, user_text, history=config.GROK_CHAT_HISTORY)
        config.GROK_CHAT_HISTORY.append({"role": "user", "content": user_text})
        config.GROK_CHAT_HISTORY.append({"role": "assistant", "content": reply})

        file_match = re.search(r'<file name="(.*?)">\n?(.*?)\n?</file>', reply, re.DOTALL)
        if file_match:
            fname = file_match.group(1).strip()
            fcontent = file_match.group(2)
            summary_text = re.sub(r'<file name=".*?">.*?</file>', "", reply, flags=re.DOTALL).strip()
            target_repo_path = resolve_repo_target_path(fname)

            config.LAST_PROPOSED_FILE = {
                "target_path": target_repo_path,
                "download_name": fname,
                "content": fcontent,
                "summary": summary_text or f"Updated `{target_repo_path}` generated via Grok AI Chat.",
            }

            if summary_text:
                await send_text_fn(summary_text, reply_markup=chat_kb)

            await send_doc_fn(
                filename=fname,
                content=fcontent,
                caption=f"📄 {fname} → maps to `{target_repo_path}`.\nSave to your device or tap 🚀 Push Directly to GitHub PR below.",
                reply_markup=chat_with_pr_kb,
            )
        else:
            await send_text_fn(reply, reply_markup=chat_kb)
    except Exception as e:
        await send_text_fn(f"❌ Grok chat error: {repr(e)}", reply_markup=chat_kb)


async def push_proposed_file_to_github_pr() -> str:
    """Commits the latest <file> attachment generated in Ask Grok AI directly to a new GitHub PR."""
    if not config.LAST_PROPOSED_FILE:
        return "⚠️ No proposed file found in memory. Ask Grok to generate an updated file first!"
    if not config.GITHUB_TOKEN:
        return "⚠️ GITHUB_TOKEN is missing in Render. Add a Fine-Grained GitHub token with Contents and Pull Requests Read/Write access."

    target_path = config.LAST_PROPOSED_FILE["target_path"]
    new_code = config.LAST_PROPOSED_FILE["content"]
    summary = config.LAST_PROPOSED_FILE.get("summary", f"Update {target_path} via Telegram Grok Chat.")

    gh_headers = {
        "Authorization": f"Bearer {config.GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    repo_api = f"https://api.github.com/repos/{config.GITHUB_REPO}"

    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            ref_resp = await client.get(f"{repo_api}/git/ref/heads/main", headers=gh_headers)
            if ref_resp.status_code != 200:
                return f"❌ GitHub branch lookup failed (HTTP {ref_resp.status_code}): {ref_resp.text[:200]}"
            main_sha = ref_resp.json()["object"]["sha"]

            file_sha = None
            file_resp = await client.get(f"{repo_api}/contents/{target_path}?ref=main", headers=gh_headers)
            if file_resp.status_code == 200:
                file_sha = file_resp.json()["sha"]
            elif file_resp.status_code != 404:
                return f"❌ Could not read {target_path} from GitHub (HTTP {file_resp.status_code})."

            branch_name = f"grok-chat-{target_path.replace('.', '-')}-{datetime.now(config.UK_TZ).strftime('%Y%m%d-%H%M%S')}"
            br_resp = await client.post(
                f"{repo_api}/git/refs",
                headers=gh_headers,
                json={"ref": f"refs/heads/{branch_name}", "sha": main_sha},
            )
            if br_resp.status_code not in (200, 201):
                return f"❌ Failed to create GitHub branch (HTTP {br_resp.status_code}): {br_resp.text[:200]}"

            encoded_code = base64.b64encode(new_code.encode("utf-8")).decode("utf-8")
            put_payload = {
                "message": f"Grok AI Chat: update {target_path}",
                "content": encoded_code,
                "branch": branch_name,
            }
            if file_sha:
                put_payload["sha"] = file_sha

            put_resp = await client.put(
                f"{repo_api}/contents/{target_path}",
                headers=gh_headers,
                json=put_payload,
            )
            if put_resp.status_code not in (200, 201):
                return f"❌ Failed to commit {target_path} to branch (HTTP {put_resp.status_code}): {put_resp.text[:200]}"

            pr_resp = await client.post(
                f"{repo_api}/pulls",
                headers=gh_headers,
                json={
                    "title": f"🚀 Grok Chat Update: {target_path}",
                    "head": branch_name,
                    "base": "main",
                    "body": f"### Proposed via Telegram Ask Grok AI\n\n**Target File:** `{target_path}`\n\n{summary}\n\n*Review the diff below and tap Merge pull request if approved.*",
                    "draft": False,
                },
            )
            if pr_resp.status_code not in (200, 201):
                return f"❌ Failed to open Pull Request (HTTP {pr_resp.status_code}): {pr_resp.text[:200]}"

            pr_url = pr_resp.json().get("html_url", "")
            return (
                f"✅ GITHUB PULL REQUEST CREATED!\n"
                f"Target File: `{target_path}`\n\n"
                f"Tap below to review & merge on GitHub:\n{pr_url}"
            )
    except Exception as e:
        return f"❌ Error pushing PR to GitHub: {repr(e)}"


async def run_grok_audit() -> str:
    def _audit_context():
        fills = cached_user_fills()[:30]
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
        return fills_summary, build_status_report("SNAPSHOT")

    fills_summary, status_snapshot = await asyncio.to_thread(_audit_context)
    recent_logs = await fetch_recent_render_logs(50)
    repo_code = await fetch_github_repo_files()

    sys_prompt = "You are an expert quantitative crypto systems engineer supervising a live Hyperliquid perpetuals bot receiving TradingView webhooks on FastAPI and Render. You can see the live repo code, fills, and Render logs. Be concise, practical, and direct. Analyse: (1) Server log health and any hidden errors, (2) Per-coin PnL, fee drag, and win/loss ratios, (3) Concrete parameter or code improvements. Format cleanly for Telegram under 2500 characters."
    user_prompt = (
        f"CURRENT ACCOUNT & BOT STATUS:\n{status_snapshot}\n\n"
        f"LAST 30 HYPERLIQUID FILLS:\n{json.dumps(fills_summary)}\n\n"
        f"RECENT RENDER SERVER LOGS:\n{recent_logs[:3000]}\n\n"
        f"LIVE REPO CODE:\n{repo_code[:18000]}"
    )
    analysis = await ask_grok(sys_prompt, user_prompt)
    config.LAST_AUDIT_SUMMARY = analysis
    return f"🧠 GROK SUPERVISOR AUDIT\n\n{analysis}"


async def deep_dive_render_logs() -> str:
    logs = await fetch_recent_render_logs(100)
    sys_prompt = "You are a senior DevOps & FastAPI reliability engineer. Inspect these Render server logs for warnings, timeouts, HTTP errors, latency spikes, or duplicate webhook blocks. Give a clear, plain-English diagnosis under 2000 characters."
    diagnosis = await ask_grok(sys_prompt, f"LAST 100 RENDER LOG LINES:\n{logs[:4000]}")
    return f"🔍 DEEP-DIVE RENDER LOGS\n\n{diagnosis}"


async def optimise_trade_sizes() -> str:
    def _specs():
        state = cached_user_state()
        equity = float(state.get("marginSummary", {}).get("accountValue", 0))
        mids = config.info.all_mids()
        coins = get_live_alert_coins(state=state) or ["LINK", "BNB", "ZEC"]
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
        return equity, coin_specs

    equity, coin_specs = await asyncio.to_thread(_specs)
    sys_prompt = "You are a quantitative Hyperliquid execution specialist. Calculate each coin's minimum step value (szDecimals * price) vs current account equity, explain any step-rounding distortion (e.g. minimum order increments forcing oversized positions on small accounts), and recommend exact USD order sizes per coin to minimise fee drag. Keep under 2000 characters."
    user_prompt = f"CURRENT EQUITY: ${equity:.2f}\nCURRENT OVERRIDE: {config.OVERRIDE_USD_AMOUNT}\nCOIN SPECS:\n{json.dumps(coin_specs, indent=2)}"
    advice = await ask_grok(sys_prompt, user_prompt)
    return f"📏 OPTIMISED TRADE SIZES\n\n{advice}"


async def grok_market_risk_check() -> str:
    news_digest = await build_news_report()
    status_snapshot = await asyncio.to_thread(build_status_report, "OPEN POSITIONS")
    sys_prompt = "You are a crypto macro risk analyst. Review the live headlines and the user's open Hyperliquid positions. Answer directly: Are any major macro events (CPI, Fed, SEC, hacks, exploits) happening or imminent today that warrant pausing new entries? Give a clear GO / CAUTION / PAUSE verdict under 1800 characters."
    verdict = await ask_grok(sys_prompt, f"{status_snapshot}\n\n{news_digest}")
    return f"🧠 GROK MARKET RISK CHECK\n\n{verdict}"


async def run_fleet_health_check() -> str:
    urls = config.FLEET_URLS if config.FLEET_URLS else ["http://127.0.0.1:8000/"]
    fleet_data = {}
    async with httpx.AsyncClient(timeout=10.0) as client:
        for url in urls:
            try:
                r = await client.get(url)
                fleet_data[url] = r.json()
            except Exception as e:
                fleet_data[url] = {"error": str(e)}

    local_status = await asyncio.to_thread(build_status_report, "PRIMARY NODE")
    sys_prompt = "You are a multi-bot crypto fleet supervisor. Summarise total equity, paused states, API key expiry countdowns, and combined PnL across all reported Render bot endpoints into a single clean Telegram summary card under 2000 characters."
    summary = await ask_grok(sys_prompt, f"FLEET ENDPOINT RESPONSES:\n{json.dumps(fleet_data, indent=2)}\n\nPRIMARY NODE DETAILS:\n{local_status}")
    return f"🤖 FLEET HEALTH CHECK\n\n{summary}"


async def create_grok_pull_request(goal: str = "Optimise execution safety, logging, and risk controls") -> str:
    if not config.XAI_API_KEY:
        return "⚠️ XAI_API_KEY is missing in Render."
    if not config.GITHUB_TOKEN:
        return "⚠️ GITHUB_TOKEN is missing in Render. Add a Fine-Grained GitHub token with Contents and Pull Requests Read/Write access."

    gh_headers = {
        "Authorization": f"Bearer {config.GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    repo_api = f"https://api.github.com/repos/{config.GITHUB_REPO}"

    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            ref_resp = await client.get(f"{repo_api}/git/ref/heads/main", headers=gh_headers)
            if ref_resp.status_code != 200:
                return f"❌ GitHub branch lookup failed (HTTP {ref_resp.status_code}): {ref_resp.text[:200]}"
            main_sha = ref_resp.json()["object"]["sha"]

            repo_snapshot = await fetch_github_repo_files()
            fills = await asyncio.to_thread(lambda: cached_user_fills()[:20])
            logs = await fetch_recent_render_logs(50)

            sys_prompt = (
                "You are a senior Python FastAPI and Hyperliquid SDK developer. Review the multi-file repository (`main.py`, `config.py`, `hyperliquid_service.py`, `telegram_ui.py`, `grok_supervisor.py`), recent fills, and logs. "
                "Pick the single best module to improve for the user's goal without breaking any existing environment variables, Telegram commands, or webhook endpoints. "
                "Return ONLY valid JSON with three keys: `file` (e.g. 'hyperliquid_service.py'), `summary` (short bullet list of changes for the PR description), and `code` (the complete updated file)."
            )
            user_prompt = (
                f"GOAL: {goal}\n\nRECENT FILLS: {json.dumps(fills[:15])}\n\n"
                f"RECENT LOGS:\n{logs[:2500]}\n\nCURRENT REPO FILES:\n{repo_snapshot[:22000]}"
            )
            raw_reply = await ask_grok(sys_prompt, user_prompt)
            cleaned = raw_reply.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            parsed = json.loads(cleaned)
            target_file = parsed.get("file", "hyperliquid_service.py").strip()
            new_code = parsed["code"]
            pr_summary = parsed.get("summary", "Automated code improvement proposed by Grok Supervisor.")

            file_sha = None
            file_resp = await client.get(f"{repo_api}/contents/{target_file}?ref=main", headers=gh_headers)
            if file_resp.status_code == 200:
                file_sha = file_resp.json()["sha"]

            branch_name = f"grok-improve-{datetime.now(config.UK_TZ).strftime('%Y%m%d-%H%M%S')}"
            br_resp = await client.post(
                f"{repo_api}/git/refs",
                headers=gh_headers,
                json={"ref": f"refs/heads/{branch_name}", "sha": main_sha},
            )
            if br_resp.status_code not in (200, 201):
                return f"❌ Failed to create GitHub branch (HTTP {br_resp.status_code}): {br_resp.text[:200]}"

            encoded_code = base64.b64encode(new_code.encode("utf-8")).decode("utf-8")
            put_payload = {
                "message": f"Grok Supervisor ({target_file}): {goal[:55]}",
                "content": encoded_code,
                "branch": branch_name,
            }
            if file_sha:
                put_payload["sha"] = file_sha

            put_resp = await client.put(
                f"{repo_api}/contents/{target_file}",
                headers=gh_headers,
                json=put_payload,
            )
            if put_resp.status_code not in (200, 201):
                return f"❌ Failed to commit code to branch (HTTP {put_resp.status_code}): {put_resp.text[:200]}"

            pr_resp = await client.post(
                f"{repo_api}/pulls",
                headers=gh_headers,
                json={
                    "title": f"🧠 Grok Improvement ({target_file}): {goal[:50]}",
                    "head": branch_name,
                    "base": "main",
                    "body": f"### Proposed by Grok Background Supervisor\n\n**Target File:** `{target_file}`\n\n{pr_summary}\n\n*Review the diff below and tap Merge pull request only if you approve.*",
                    "draft": True,
                },
            )
            if pr_resp.status_code not in (200, 201):
                return f"❌ Failed to open Pull Request (HTTP {pr_resp.status_code}): {pr_resp.text[:200]}"

            pr_url = pr_resp.json().get("html_url", "")
            return (
                f"✅ GROK DRAFT PULL REQUEST CREATED!\n"
                f"Target File: `{target_file}`\n\n"
                f"{pr_summary}\n\n"
                f"Review & Merge on GitHub:\n{pr_url}"
            )
    except Exception as e:
        return f"❌ Error creating Grok Pull Request: {repr(e)}"
