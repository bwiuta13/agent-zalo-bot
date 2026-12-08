"""Cấu hình từ .env và lời gọi Zalo Bot API (https://bot.zapps.me/docs/call-api/)."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv

log = logging.getLogger(__name__)
ZALO_API = "https://bot-api.zaloplatforms.com"


@dataclass
class Settings:
    zalo_token: str
    webhook_secret: str
    base_url: str
    api_key: str
    model: str
    timeout: float
    group_triggers: list[str]
    history_messages: int
    system_prompt: str
    host: str
    port: int
    db_path: str
    reminder_hours: float
    reminder_interval: float
    retention_days: float
    ingest_secret: str = ""  # secret của service listener (zca-js) gửi tin nhóm sang /internal/ingest
    listener_action_url: str = ""  # cổng hành động của listener (tài khoản phụ); trống = không dùng


def load_settings() -> Settings:
    load_dotenv()
    env = os.environ.get
    return Settings(
        zalo_token=env("ZALO_BOT_TOKEN", "").strip(),
        webhook_secret=env("ZALO_WEBHOOK_SECRET", "").strip(),
        base_url=env("OPENAI_BASE_URL", "https://tokenplan.api.greennode.ai/v1").rstrip("/"),
        api_key=env("OPENAI_API_KEY", "").strip(),
        model=env("AI_TEXT_MODEL", "deepseek/deepseek-v4.1-flash"),
        timeout=float(env("OPENAI_REQUEST_TIMEOUT_SECONDS", "90")),
        group_triggers=[t.strip().lower() for t in env("GROUP_TRIGGERS", "").split(",") if t.strip()],
        history_messages=int(env("HISTORY_MESSAGES", "20")),
        system_prompt=env("SYSTEM_PROMPT", "").strip(),
        host=env("HOST", "127.0.0.1"),
        port=int(env("PORT", "8790")),
        db_path=env("DB_PATH", "data/zalo_agent.db"),
        reminder_hours=float(env("REMINDER_HOURS_BEFORE", "3")),
        reminder_interval=float(env("REMINDER_CHECK_SECONDS", "30")),
        retention_days=float(env("MESSAGE_RETENTION_DAYS", "7")),
        ingest_secret=env("INGEST_SECRET", "").strip(),
        listener_action_url=env("LISTENER_ACTION_URL", "").strip(),
    )


async def zalo_call(client: httpx.AsyncClient, token: str, method: str, payload: dict | None = None) -> dict:
    """Gọi một method của Zalo Bot API, luôn trả về dict dạng {ok, result | error_code, description}.

    Không bao giờ log URL vì URL chứa Bot Token.
    """
    try:
        resp = await client.post(f"{ZALO_API}/bot{token}/{method}", json=payload or {}, timeout=30)
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Zalo %s lỗi kết nối: %s", method, type(e).__name__)
        return {"ok": False, "error_code": None, "description": f"Lỗi kết nối tới Zalo ({type(e).__name__})"}
    if not isinstance(data, dict):
        return {"ok": False, "error_code": resp.status_code, "description": "Phản hồi không phải JSON object"}
    if not data.get("ok"):
        log.warning("Zalo %s thất bại: error_code=%s description=%s",
                    method, data.get("error_code"), data.get("description"))
    return data
