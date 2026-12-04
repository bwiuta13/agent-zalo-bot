"""Phần dùng chung cho mọi tính năng: đăng ký tool/job, ngữ cảnh, thời gian, gửi tin Zalo, gọi GLM.

Mỗi tính năng (thư mục features/) tự đăng ký:
- tool cho GLM bằng @tool(...): handler `async def f(ctx: Ctx, args: dict) -> dict`, kết quả trả lại cho GLM
- job chạy nền bằng @job: `async def f(env: Env, now: datetime)`, scheduler gọi mỗi REMINDER_CHECK_SECONDS
- bảng SQLite bằng SCHEMAS.append(...)
"""
from __future__ import annotations

import itertools
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from .zalo import Settings, zalo_call

log = logging.getLogger(__name__)

VN_TZ = timezone(timedelta(hours=7))  # Việt Nam không có giờ mùa hè
WEEKDAYS = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]
ZALO_TEXT_LIMIT = 1900  # sendMessage cho tối đa 2000 ký tự, chừa chỗ cho markup

TOOLS: list[dict] = []
HANDLERS: dict = {}
JOBS: list = []
SCHEMAS: list[str] = []


def tool(name: str, description: str, properties: dict | None = None, required: tuple = ()):
    def register(fn):
        TOOLS.append({"type": "function", "function": {
            "name": name, "description": description,
            "parameters": {"type": "object", "properties": properties or {}, "required": list(required)}}})
        HANDLERS[name] = fn
        return fn
    return register


def job(fn):
    JOBS.append(fn)
    return fn


@dataclass
class Env:
    s: Settings
    db: sqlite3.Connection
    client: httpx.AsyncClient


@dataclass
class Ctx:
    """Ngữ cảnh của một lượt trả lời: tool chỉ được đụng tới dữ liệu của chat_id này."""
    env: Env
    chat_id: str
    chat_type: str
    sender_id: str
    sender_name: str
    now_ts: int
    sticker: str | None = None  # send_sticker đặt vào, gửi sau tin chữ
    cards: list[str] = field(default_factory=list)  # tin định dạng sẵn (vd thẻ thời tiết), gửi trước tin chữ
    turn: int = field(default_factory=itertools.count(1).__next__)  # số thứ tự lượt trả lời, không bao giờ lặp lại


def parse_ts(value) -> int | None:
    """'YYYY-MM-DD HH:MM' (giờ Việt Nam nếu không ghi múi giờ) -> Unix timestamp, sai định dạng -> None."""
    try:
        d = datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
    return int((d if d.tzinfo else d.replace(tzinfo=VN_TZ)).timestamp())


def when(ts: int) -> str:
    d = datetime.fromtimestamp(ts, VN_TZ)
    return f"{WEEKDAYS[d.weekday()]} {d:%d/%m/%Y} lúc {d:%H:%M}"


def fold(text) -> str:
    """Bỏ dấu, chữ thường, gộp khoảng trắng: so khớp đáp án/lựa chọn không phân biệt dấu."""
    text = unicodedata.normalize("NFD", str(text or "").lower().replace("đ", "d"))
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text)).strip()


async def send(env: Env, chat_id: str, text: str, markdown: bool = True) -> bool:
    """Gửi tin chữ, tự cắt theo dòng để mỗi tin không vượt giới hạn 2000 ký tự của sendMessage."""
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > ZALO_TEXT_LIMIT:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:ZALO_TEXT_LIMIT])
            line = line[ZALO_TEXT_LIMIT:]
        if current and len(current) + 1 + len(line) > ZALO_TEXT_LIMIT:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current.strip():
        chunks.append(current)
    ok = True
    for chunk in chunks:
        res = await zalo_call(env.client, env.s.zalo_token, "sendMessage",
                              {"chat_id": chat_id, "text": chunk, **({"parse_mode": "markdown"} if markdown else {})})
        ok = ok and bool(res.get("ok"))
    return ok


async def llm(env: Env, messages: list[dict], tools: list[dict] | None = None) -> dict:
    """Một lượt GLM /chat/completions (không stream), trả về message. Lỗi mạng/định dạng thì raise."""
    body = {"model": env.s.model, "temperature": 0.6, "max_tokens": 8000, "stream": False, "messages": messages}
    if tools:
        body.update(tools=tools, tool_choice="auto")
    resp = await env.client.post(f"{env.s.base_url}/chat/completions", json=body, timeout=env.s.timeout,
                                 headers={"Authorization": f"Bearer {env.s.api_key}"})
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]


async def llm_text(env: Env, system: str, user: str) -> str:
    """GLM viết một đoạn chữ cho job chạy nền (bản tin, lời chúc...). Lỗi thì trả "" để job dùng mẫu dự phòng."""
    try:
        msg = await llm(env, [{"role": "system", "content": system}, {"role": "user", "content": user}])
        return (msg.get("content") or "").strip()
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
        log.warning("GLM lỗi (%s) khi viết nội dung cho job", type(e).__name__)
        return ""


def due_daily(env: Env, chat_id: str, name: str, hhmm: str, now: datetime, grace_minutes: int = 120) -> bool:
    """True đúng một lần mỗi ngày khi đã tới giờ hhmm (trễ quá grace_minutes thì bỏ qua hôm đó)."""
    hour, minute = map(int, hhmm.split(":"))
    scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    today = now.strftime("%Y-%m-%d")
    row = env.db.execute("SELECT run_key FROM job_runs WHERE chat_id = ? AND job = ?", (chat_id, name)).fetchone()
    if row and row["run_key"] == today or now < scheduled:
        return False
    env.db.execute("INSERT INTO job_runs (chat_id, job, run_key) VALUES (?, ?, ?) "
                   "ON CONFLICT(chat_id, job) DO UPDATE SET run_key = excluded.run_key", (chat_id, name, today))
    env.db.commit()
    return now - scheduled <= timedelta(minutes=grace_minutes)


SCHEMAS.append("CREATE TABLE IF NOT EXISTS job_runs (chat_id TEXT NOT NULL, job TEXT NOT NULL, run_key TEXT, "
               "PRIMARY KEY (chat_id, job))")
