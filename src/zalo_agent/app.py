"""FastAPI nhận webhook Zalo Bot, hỏi GLM và trả lời vào đúng cuộc trò chuyện (1-1 hoặc nhóm).

Zalo yêu cầu webhook trả 2xx thật nhanh (outcome webhook.err.unreachable khi chậm), nên route
/webhook chỉ kiểm tra secret, lọc sự kiện rồi đẩy việc gọi GLM + sendMessage sang BackgroundTasks.
Trong nhóm (chat_type GROUP, Beta), chat.id là ID nhóm: trả lời bằng chat.id chứ không phải from.id.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
from collections import deque
from contextlib import asynccontextmanager

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse

from .zalo import Settings, load_settings, zalo_call

log = logging.getLogger(__name__)

DEFAULT_SYSTEM_PROMPT = (
    "Bạn là trợ lý AI thân thiện trên Zalo, trả lời bằng tiếng Việt, ngắn gọn, đi thẳng vào ý. "
    "Định dạng: chỉ dùng **đậm**, *nghiêng*, gạch đầu dòng và danh sách đánh số; không dùng bảng, "
    "không dùng khối code nhiều dòng. Mỗi câu trả lời nên dưới 1500 ký tự."
)
ZALO_TEXT_LIMIT = 1900  # sendMessage cho tối đa 2000 ký tự, chừa chỗ cho markup
SEEN_LIMIT = 2000
NON_TEXT_EVENTS = {"message.image.received", "message.sticker.received",
                   "message.voice.received", "message.file.received"}
LLM_ERROR_TEXT = "Xin lỗi, mình đang mất kết nối tới AI, bạn thử lại sau ít phút nhé."


def create_app(s: Settings | None = None) -> FastAPI:
    s = s or load_settings()
    state: dict = {}
    history: dict[str, deque] = {}       # chat.id -> các message gần nhất (role/content) gửi cho GLM
    locks: dict[str, asyncio.Lock] = {}  # mỗi cuộc trò chuyện trả lời lần lượt, giữ đúng thứ tự
    seen: dict[str, None] = {}           # message_id đã nhận, chống xử lý trùng khi Zalo gửi lại

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with httpx.AsyncClient() as client:
            state["client"] = client
            yield

    app = FastAPI(title="Zalo GLM Agent", lifespan=lifespan)

    async def reply(chat_id: str, chat_type: str) -> None:
        client: httpx.AsyncClient = state["client"]
        async with locks.setdefault(chat_id, asyncio.Lock()):
            await zalo_call(client, s.zalo_token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
            system = s.system_prompt or DEFAULT_SYSTEM_PROMPT
            if chat_type == "GROUP":
                system += ("\n\nĐây là nhóm chat nhiều người. Mỗi tin nhắn người dùng có dạng "
                           "\"Tên: nội dung\". Trả lời người vừa gọi bạn, có thể gọi tên họ.")
            body = {"model": s.model, "temperature": 0.6, "max_tokens": 8000, "stream": False,
                    "messages": [{"role": "system", "content": system}, *history[chat_id]]}
            try:
                resp = await client.post(f"{s.base_url}/chat/completions", json=body, timeout=s.timeout,
                                         headers={"Authorization": f"Bearer {s.api_key}"})
                resp.raise_for_status()
                answer = (resp.json()["choices"][0]["message"].get("content") or "").strip()
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
                log.warning("GLM lỗi (%s) khi trả lời chat %s", type(e).__name__, chat_id)
                answer = ""
            if answer:
                history[chat_id].append({"role": "assistant", "content": answer})
            text = answer or LLM_ERROR_TEXT
            # Cắt theo dòng để không vượt giới hạn 2000 ký tự của sendMessage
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
            for chunk in chunks:
                await zalo_call(client, s.zalo_token, "sendMessage",
                                {"chat_id": chat_id, "text": chunk, "parse_mode": "markdown"})

    async def send_text(chat_id: str, text: str) -> None:
        await zalo_call(state["client"], s.zalo_token, "sendMessage", {"chat_id": chat_id, "text": text})

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.post("/webhook")
    async def webhook(request: Request, background: BackgroundTasks):
        token = request.headers.get("x-bot-api-secret-token", "").encode()
        if not s.webhook_secret or not hmac.compare_digest(token, s.webhook_secret.encode()):
            return JSONResponse({"message": "Unauthorized"}, status_code=403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        msg = body.get("message") if isinstance(body, dict) else None
        if not isinstance(msg, dict):  # testWebhook hoặc sự kiện không có tin nhắn: chỉ cần trả 2xx
            return {"message": "Success"}
        event = body.get("event_name", "")
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        chat_id, chat_type = str(chat.get("id") or ""), chat.get("chat_type") or "PRIVATE"
        message_id = str(msg.get("message_id") or "")
        if not chat_id or sender.get("is_bot"):
            return {"message": "Success"}
        if message_id:
            if message_id in seen:
                return {"message": "Success"}
            seen[message_id] = None
            if len(seen) > SEEN_LIMIT:
                seen.pop(next(iter(seen)))
        log.info("Nhận %s từ %s chat %s (%s)", event, sender.get("id"), chat_id, chat_type)

        if event == "message.text.received":
            text = (msg.get("text") or "").strip()
        elif event == "message.link.received":
            text = " ".join(p for p in (msg.get("text"), msg.get("title"), msg.get("description"),
                                        msg.get("link_url")) if p).strip()
        else:
            # Ảnh/sticker/thoại/tệp: GLM text chưa đọc được. Chỉ báo trong chat 1-1 để khỏi làm phiền nhóm.
            if event in NON_TEXT_EVENTS and chat_type != "GROUP":
                background.add_task(send_text, chat_id, "Hiện mình mới đọc được tin nhắn chữ và liên kết thôi nhé.")
            return {"message": "Success"}
        if not text:
            return {"message": "Success"}

        if text.lower() in ("/reset", "/clear"):
            history.pop(chat_id, None)
            background.add_task(send_text, chat_id, "Đã xóa ngữ cảnh cuộc trò chuyện.")
            return {"message": "Success"}

        name = sender.get("display_name") or "Người dùng"
        turns = history.setdefault(chat_id, deque(maxlen=max(s.history_messages, 1)))
        turns.append({"role": "user", "content": f"{name}: {text}" if chat_type == "GROUP" else text})
        # Trong nhóm vẫn lưu tin nhắn làm ngữ cảnh, nhưng chỉ trả lời khi có từ kích hoạt (nếu đã cấu hình)
        if chat_type == "GROUP" and s.group_triggers and not any(t in text.lower() for t in s.group_triggers):
            return {"message": "Success"}
        background.add_task(reply, chat_id, chat_type)
        return {"message": "Success"}

    return app
