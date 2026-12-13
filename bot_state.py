"""Persist pause, block, leverage, and size so a restart does not silently reset them.

Render's filesystem is wiped on every deploy, restart, and spin-down unless a
persistent disk is mounted. `runtime_state_path()` uses, in order:

1. `BOT_STATE_PATH` when it is set.
2. `/var/data/bot_state.json` when that directory exists (a disk mounted at
   `/var/data`).
3. `bot_state.json` next to this file, which only lasts until the next restart.

When no file exists yet, `BOT_PAUSED`, `BLOCKED_COINS`, `LEVERAGE_SETTINGS`
(`COIN:LEVERAGE` comma list), and `OVERRIDE_USD_AMOUNT` seed the first values.
The file wins over those variables once it has been written.
"""

import json
import os

_ENV_KEYS = ("BOT_PAUSED", "BLOCKED_COINS", "LEVERAGE_SETTINGS", "OVERRIDE_USD_AMOUNT")


def runtime_state_path(env=None, exists_dir=None) -> str:
    env = os.environ if env is None else env
    explicit = str(env.get("BOT_STATE_PATH", "")).strip()
    if explicit:
        return explicit
    if exists_dir is None:
        exists_dir = os.path.isdir
    if exists_dir("/var/data"):
        return "/var/data/bot_state.json"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_state.json")


def _normalize(data: dict) -> dict:
    override = data.get("override_usd_amount", None)
    leverage = {}
    for coin, lev in (data.get("leverage_settings") or {}).items():
        name = str(coin).strip().upper()
        if name:
            leverage[name] = int(lev)
    return {
        "bot_paused": bool(data.get("bot_paused", False)),
        "override_usd_amount": None if override is None else float(override),
        "blocked_coins": [str(c).strip().upper() for c in data.get("blocked_coins", []) if str(c).strip()],
        "leverage_settings": leverage,
    }


def save_runtime_state(path: str, paused: bool, override, blocked, leverage) -> None:
    payload = _normalize(
        {
            "bot_paused": paused,
            "override_usd_amount": override,
            "blocked_coins": list(blocked),
            "leverage_settings": dict(leverage),
        }
    )
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.write("\n")
    os.replace(temporary, path)


def load_runtime_state(path: str) -> dict | None:
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("runtime state file must contain a JSON object")
    return _normalize(data)


def env_has_runtime_seed(env=None) -> bool:
    env = os.environ if env is None else env
    return any(str(env.get(key, "")).strip() for key in _ENV_KEYS)


def seed_from_env(env=None) -> dict:
    env = os.environ if env is None else env
    paused_raw = str(env.get("BOT_PAUSED", "")).strip().lower()
    leverage = {}
    for part in str(env.get("LEVERAGE_SETTINGS", "")).split(","):
        if ":" not in part:
            continue
        coin, lev = part.split(":", 1)
        name = coin.strip().upper()
        if not name:
            continue
        leverage[name] = int(lev.strip())
    raw_size = str(env.get("OVERRIDE_USD_AMOUNT", "")).strip()
    override = float(raw_size) if raw_size else None
    return _normalize(
        {
            "bot_paused": paused_raw in {"1", "true", "yes", "on"},
            "override_usd_amount": override,
            "blocked_coins": str(env.get("BLOCKED_COINS", "")).split(","),
            "leverage_settings": leverage,
        }
    )


def apply_payload(target, payload: dict) -> None:
    """Copy a normalized payload onto a module or namespace."""
    target.BOT_PAUSED = bool(payload["bot_paused"])
    target.OVERRIDE_USD_AMOUNT = payload["override_usd_amount"]
    target.BLOCKED_COINS.clear()
    target.BLOCKED_COINS.update(payload["blocked_coins"])
    target.LEVERAGE_SETTINGS.clear()
    target.LEVERAGE_SETTINGS.update(payload["leverage_settings"])
