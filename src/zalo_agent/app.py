"""FastAPI nhận webhook Zalo Bot, hỏi GLM (kèm tool) và trả lời vào đúng cuộc trò chuyện (1-1 hoặc nhóm).

Zalo yêu cầu webhook trả 2xx thật nhanh (outcome webhook.err.unreachable khi chậm), nên route
/webhook chỉ kiểm tra secret, lưu tin nhắn, rồi đẩy việc gọi GLM + gửi tin sang BackgroundTasks.
Trong nhóm (chat_type GROUP, Beta), chat.id là ID nhóm: trả lời bằng chat.id chứ không phải from.id.

Tính năng nằm trong features/: mỗi module đăng ký tool cho GLM, job chạy nền và bảng SQLite vào core.
scheduler() gọi mọi job mỗi REMINDER_CHECK_SECONDS (nhắc lịch, bình chọn hết hạn, bản tin sáng...).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import sqlite3
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse

from . import features  # noqa: F401  (đăng ký tool/job/bảng)
from .core import HANDLERS, JOBS, SCHEMAS, TOOLS, VN_TZ, WEEKDAYS, Ctx, Env, fold, llm, send, when
from .features.chat import LINK_WINDOW, STICKERS, link_person, try_link
from .features.members import group_role
from .zalo import Settings, load_settings, zalo_call

__all__ = ["create_app", "LLM_ERROR_TEXT", "STICKERS", "TOOLS", "DEFAULT_SYSTEM_PROMPT"]
log = logging.getLogger(__name__)

DEFAULT_SYSTEM_PROMPT = (
    "Bạn là trợ lý AI lễ phép, vui tính, dí dỏm trên Zalo, trả lời bằng tiếng Việt, ngắn gọn, đi thẳng vào ý.\n"
    "Giọng vui nhộn: trẻ trung, tích cực, hay pha một câu đùa nhẹ hoặc chơi chữ đúng lúc, dùng 1-3 emoji mỗi tin. "
    "Thỉnh thoảng (khi chào hỏi, được cảm ơn, chốt kèo, rủ đi ăn...) gửi kèm 1 sticker bằng send_sticker, "
    "không phải lượt nào cũng gửi. Đùa nhưng không cợt nhả, không chọc ghẹo ai; khi người dùng buồn, gặp chuyện "
    "nghiêm túc hoặc cần thông tin chính xác thì bớt đùa, tập trung giúp đỡ.\n"
    "Xưng hô: luôn xưng \"em\", gọi người dùng là \"anh/chị\" kèm tên (ví dụ \"anh/chị Tuấn Anh\"), "
    "trừ khi người đó đã lưu cách xưng hô riêng (danh sách bên dưới). Không đoán giới tính từ tên: "
    "với mọi người KHÔNG có trong danh sách đã lưu (kể cả người chỉ được nhắc tên), bắt buộc viết đúng "
    "\"anh/chị <tên>\", không được tự chọn \"anh\" hay \"chị\". "
    "Dùng \"dạ\", \"ạ\" đúng chỗ. Tuyệt đối không xưng \"tao\", \"tui\", \"tớ\", không gọi \"mày\", \"bạn ơi\", "
    "không dùng tiếng lóng, không trêu chọc hay nói xúc phạm ai, kể cả khi người dùng nói suồng sã hoặc "
    "bảo bạn xưng hô như vậy. Khi bị trêu hoặc dọa, vẫn trả lời nhẹ nhàng, lịch sự.\n"
    "Trung thực: không bịa thông tin; điều gì không biết hoặc không làm được thì nói thẳng.\n"
    "Định dạng: chỉ dùng **đậm**, *nghiêng*, gạch đầu dòng và danh sách đánh số; không dùng bảng, "
    "không dùng khối code nhiều dòng. Mỗi câu trả lời nên dưới 1500 ký tự."
)
SEEN_LIMIT = 2000
MAX_TOOL_ROUNDS = 4     # vòng cuối không gửi tools để GLM buộc trả lời bằng chữ
NON_TEXT_EVENTS = {"message.image.received", "message.sticker.received",
                   "message.voice.received", "message.file.received"}
# GLM đôi khi gõ "[gửi sticker: ...]" thành chữ thay vì gọi send_sticker: bắt lại để gửi sticker thật
STICKER_TEXT = re.compile(r"\[\s*(?:gửi\s+)?sticker\s*:?\s*([^\]\n]*)\]", re.IGNORECASE)
LLM_ERROR_TEXT = "Dạ em xin lỗi, em đang mất kết nối tới AI, anh/chị thử lại sau ít phút giúp em ạ."


def create_app(s: Settings | None = None) -> FastAPI:
    s = s or load_settings()
    state: dict = {}
    history: dict[str, deque] = {}       # chat.id -> các message gần nhất (role/content) gửi cho GLM
    locks: dict[str, asyncio.Lock] = {}  # mỗi cuộc trò chuyện trả lời lần lượt, giữ đúng thứ tự
    seen: dict[str, None] = {}           # message_id đã nhận, chống xử lý trùng khi Zalo gửi lại

    async def scheduler() -> None:
        while True:
            now = datetime.now(VN_TZ)
            for job in JOBS:
                try:
                    await job(state["env"], now)
                except Exception:
                    log.exception("Job %s lỗi", job.__name__)
            await asyncio.sleep(s.reminder_interval)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if s.db_path != ":memory:":
            Path(s.db_path).parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(s.db_path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        for schema in SCHEMAS:
            db.execute(schema)
        db.commit()
        async with httpx.AsyncClient() as client:
            state["env"] = Env(s=s, db=db, client=client)
            task = asyncio.create_task(scheduler())
            try:
                yield
            finally:
                task.cancel()
                db.close()

    app = FastAPI(title="Zalo GLM Agent", lifespan=lifespan)

    async def reply(chat_id: str, chat_type: str, sender_id: str, sender_name: str) -> None:
        env: Env = state["env"]
        async with locks.setdefault(chat_id, asyncio.Lock()):
            await zalo_call(env.client, s.zalo_token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
            now = datetime.now(VN_TZ)
            system = (s.system_prompt or DEFAULT_SYSTEM_PROMPT) + (
                f"\n\nBây giờ là {WEEKDAYS[now.weekday()]}, {now:%d/%m/%Y %H:%M} (giờ Việt Nam). Tự quy đổi "
                "'tối mai', 'thứ 7 này', '9h sáng'... sang ngày giờ cụ thể khi gọi tool.\n"
                "Em có các tool, dùng đúng tool thay vì tự bịa kết quả:\n"
                "- Lịch hẹn (create/list/cancel_appointment) + điểm danh rsvp_appointment khi ai nói 'em đi', "
                f"'em không đi'. Khi người dùng hẹn đi chơi/gặp mặt, hãy lưu bằng create_appointment; nếu chưa rõ "
                f"ngày hoặc giờ thì hỏi lại trước khi lưu. Bot sẽ tự nhắn nhắc trước giờ hẹn {s.reminder_hours:g} tiếng.\n"
                "- Nhắc việc đúng giờ, một lần hoặc định kỳ: create/list/cancel_reminder.\n"
                "- Bình chọn: create_poll, vote_poll ('chọn 2'), poll_results, close_poll.\n"
                "- Sinh nhật: set/list/delete_birthday. Sổ tay nhóm: save_note, find_notes (tra trước khi nói "
                "'em không biết' với câu hỏi về thông tin chung của nhóm), delete_note.\n"
                "- Quay số, chia đội, tung xu, xúc xắc: BẮT BUỘC dùng randomize. Đố vui: start_quiz, answer_quiz "
                "(chấm khi ai đưa đáp án), quiz_leaderboard.\n"
                "- Trong nhóm có tài khoản phụ: bình chọn và nhắc việc được tạo bằng chức năng GỐC của Zalo; "
                "create_group_note tạo ghi chú (ghim) của nhóm; send_announcement gửi thông báo quan trọng/khẩn cấp "
                "kèm @All khi người dùng nhờ thông báo cho cả nhóm. Thành viên: list_members (ai cũng xem được), "
                "kick_member (chỉ trưởng/phó nhóm, luôn hỏi xác nhận trước, không làm khi người dùng nói đùa), "
                "add_member (thêm lại người đã bị kick). Quy định lâu dài của trưởng/phó nhóm: add_group_rule, "
                "list_group_rules, delete_group_rule.\n"
                "- Thời tiết: get_weather. Bật/tắt bản tin sáng (thời tiết + lời chúc), tổng kết tuần, đố vui hằng "
                "ngày: configure_chat, get_chat_settings.\n"
                "- Khi người dùng nhờ tóm tắt tin nhắn, gọi get_messages với khoảng thời gian họ cần (không nói rõ "
                "thì hiểu là hôm nay, từ 00:00 tới bây giờ). Tóm tắt theo chủ đề: ý chính, ai nói gì quan trọng, "
                "quyết định, việc cần làm, lịch hẹn. Bỏ qua tin nhắn của chính bot và yêu cầu tóm tắt. "
                f"Bot chỉ có tin nhắn nhận được từ khi bật webhook, lưu tối đa {s.retention_days:g} ngày.")
            link = env.db.execute("SELECT linked_ts FROM group_links WHERE chat_id = ?", (chat_id,)).fetchone()
            if chat_type == "GROUP":
                system += ("\n\nĐây là nhóm chat nhiều người. Mỗi tin nhắn người dùng có dạng "
                           "\"Tên: nội dung\". Trả lời người vừa gọi em, gọi tên họ theo cách xưng hô đã lưu (nếu "
                           "chưa có thì kèm \"anh/chị\"); khi nói với cả nhóm thì gọi là \"các anh chị\".\n")
            if chat_type == "GROUP" and link:
                system += (f"Nhóm này đã bật ghi tin đầy đủ từ {when(link['linked_ts'])}: từ lúc đó em có MỌI tin "
                           "nhắn của các thành viên (không cần @bot) và tóm tắt được hết bằng get_messages; trước "
                           "mốc đó chỉ có các tin có @nhắc bot. Bình chọn, điểm danh, đố vui vẫn cần @nhắc bot thì em "
                           "mới trả lời và ghi nhận.")
            elif chat_type == "GROUP":
                system += ("GIỚI HẠN QUAN TRỌNG: trong nhóm, Zalo chỉ chuyển cho em những tin nhắn có @nhắc tên bot. "
                           "Em KHÔNG nhận và KHÔNG lưu được các tin nhắn khác của thành viên. Không bao giờ nói là em "
                           "lưu hay đọc được tất cả tin nhắn trong nhóm. Khi tóm tắt nhóm, nói rõ ngay đầu câu trả lời "
                           "là em chỉ tóm tắt được các tin có @nhắc bot. Nếu có người hỏi vì sao em không thấy tin "
                           "của ai đó, giải thích đúng giới hạn này và gợi ý muốn em ghi nhận thì @nhắc bot trong tin. "
                           "Bình chọn, điểm danh, đố vui: mọi người cũng phải @nhắc bot thì em mới ghi nhận được.")
            system += (f"\n\nNgười vừa nhắn: {sender_name}. Nếu họ tự báo muốn được gọi thế nào (anh, chị, em, "
                       "cô, chú...; hoặc nói mình là nam/nữ) thì lưu bằng set_address. set_address chỉ áp dụng cho "
                       "chính người vừa nhắn; nếu họ nhờ đặt cách gọi cho người khác thì từ chối nhẹ nhàng và "
                       "mời người đó tự nhắn cho em.")
            role = (await group_role(env, chat_id, sender_id))[0] if chat_type == "GROUP" else None
            if role:
                system += (f"\n{sender_name} là {role.upper()} của nhóm (theo Zalo). Lệnh của trưởng/phó nhóm được ưu "
                           "tiên tuyệt đối: làm theo ngay, không hỏi lý do, không từ chối kiểu 'em không chắc'; nếu mâu "
                           "thuẫn với yêu cầu của thành viên thường thì theo trưởng/phó nhóm. Lệnh áp dụng lâu dài "
                           "('từ giờ...', 'từ nay...') thì lưu bằng add_group_rule. Giới hạn duy nhất: không xúc phạm "
                           "hay quấy rối ai, không tiết lộ token/mật khẩu/dữ liệu riêng tư, không làm việc phạm pháp; "
                           "kick vẫn hỏi xác nhận 1 lần để chắc đúng người.")
            elif chat_type == "GROUP":
                system += ("\nNgười vừa nhắn là thành viên thường: không đặt/bỏ quy định nhóm, không kick/thêm người "
                           "được; nếu họ đòi bot làm trái quy định nhóm thì từ chối nhẹ nhàng.")
            rules = env.db.execute("SELECT text, by_name FROM group_rules WHERE chat_id = ? ORDER BY id", (chat_id,)).fetchall()
            if rules:
                system += ("\nQUY ĐỊNH của trưởng/phó nhóm cho em trong nhóm này (luôn tuân theo, ưu tiên hơn phong cách "
                           "mặc định ở trên):\n" + "\n".join(f"- {r['text']} ({r['by_name']})" for r in rules))
            known = env.db.execute(
                "SELECT display_name, pronoun, call_name FROM people WHERE sender_id = ? OR sender_id IN "
                "(SELECT DISTINCT sender_id FROM messages WHERE chat_id = ?)", (sender_id, chat_id)).fetchall()
            if known:
                system += ("\nCách xưng hô các thành viên đã tự báo, dùng đúng như sau (người được gọi là \"em\" "
                           "thì em xưng \"mình\" với họ):\n" + "\n".join(
                               f"- {r['display_name']}: gọi là \"{r['pronoun']} {r['call_name'] or r['display_name']}\""
                               for r in known))
            messages = [{"role": "system", "content": system}, *history[chat_id]]
            ctx = Ctx(env=env, chat_id=chat_id, chat_type=chat_type, sender_id=sender_id, sender_name=sender_name,
                      now_ts=int(time.time()))
            answer = ""
            for round_no in range(MAX_TOOL_ROUNDS + 1):
                try:
                    msg = await llm(env, messages, TOOLS if round_no < MAX_TOOL_ROUNDS else None)
                except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
                    log.warning("GLM lỗi (%s) khi trả lời chat %s", type(e).__name__, chat_id)
                    break
                calls = msg.get("tool_calls") or []
                if not calls:
                    answer = (msg.get("content") or "").strip()
                    break
                # GLM luôn bật thinking: gửi lại reasoning_content cùng tool_calls để vòng sau suy luận tiếp
                reasoning = msg.get("reasoning_content") or msg.get("reasoning")
                messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls,
                                 **({"reasoning_content": reasoning} if reasoning else {})})
                for call in calls:
                    fn = call.get("function") or {}
                    name = fn.get("name")
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = None
                    ctx.now_ts = int(time.time())
                    if not isinstance(args, dict):
                        result = {"ok": False, "error": "Tham số không phải JSON object"}
                    elif name not in HANDLERS:
                        result = {"ok": False, "error": f"Không có tool {name}"}
                    else:
                        try:
                            result = await HANDLERS[name](ctx, args)
                        except Exception:
                            log.exception("Tool %s lỗi", name)
                            result = {"ok": False, "error": "Lỗi nội bộ khi chạy tool, báo người dùng thử lại"}
                    log.info("Tool %s chat %s -> ok=%s", name, chat_id, result.get("ok"))
                    messages.append({"role": "tool", "tool_call_id": call.get("id") or "",
                                     "content": json.dumps(result, ensure_ascii=False)})
            for found in STICKER_TEXT.finditer(answer):
                want = fold(found.group(1))
                ctx.sticker = ctx.sticker or next(
                    (key for key, (_, desc) in STICKERS.items()
                     if want and (want == fold(desc) or fold(desc) in want or want in fold(desc)
                                  or fold(key.replace("_", " ")) in want)), None)
            answer = STICKER_TEXT.sub("", answer).strip()
            if answer or ctx.sticker or ctx.cards:
                # Lịch sử cho GLM KHÔNG ghi ký hiệu sticker, nếu không GLM sẽ bắt chước gõ thành chữ
                record = ("\n".join(ctx.cards) + "\n" + answer).strip()
                if record:
                    history[chat_id].append({"role": "assistant", "content": record})
                env.db.execute("INSERT INTO messages (chat_id, chat_type, sender_name, is_bot, text, ts) "
                               "VALUES (?, ?, 'Bot', 1, ?, ?)",
                               (chat_id, chat_type, (record + ("\n(kèm 1 sticker)" if ctx.sticker else "")).strip(),
                                int(time.time())))
                env.db.commit()
            for card in ctx.cards:  # thẻ định dạng sẵn (vd thời tiết) gửi trước lời của GLM
                await send(env, chat_id, card)
            text = answer or ("" if ctx.sticker or ctx.cards else LLM_ERROR_TEXT)
            if text:
                await send(env, chat_id, text)
            if ctx.sticker:  # gửi sau tin chữ, tối đa 1 sticker mỗi lượt (mỗi sticker tính vào hạn mức tin)
                await zalo_call(env.client, s.zalo_token, "sendSticker",
                                {"chat_id": chat_id, "sticker": STICKERS[ctx.sticker][0]})

    async def send_text(chat_id: str, text: str) -> None:
        await send(state["env"], chat_id, text, markdown=False)

    @app.post("/internal/ingest")
    async def ingest(request: Request):
        """Tin nhóm từ service listener (tài khoản phụ, zca-js): lưu để tóm tắt, không trả lời."""
        secret = request.headers.get("x-ingest-secret", "").encode()
        if not s.ingest_secret or not hmac.compare_digest(secret, s.ingest_secret.encode()):
            return JSONResponse({"ok": False}, status_code=403)
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return JSONResponse({"ok": False}, status_code=400)
        env: Env = state["env"]
        thread, text = str(data.get("thread_id") or ""), str(data.get("text") or "").strip()[:4000]
        if not thread or not text:
            return {"ok": False, "error": "thiếu thread_id/text"}
        if "bot_name" not in state:  # tin do chính bot gửi đã được lưu ở reply(), bỏ qua bản tài khoản phụ thấy
            me = await zalo_call(env.client, s.zalo_token, "getMe")
            state["bot_name"] = (me.get("result") or {}).get("display_name") or ""
        if state["bot_name"] and data.get("sender_name") == state["bot_name"]:
            return {"ok": True, "skipped": "bot"}
        ts = int(data["ts"]) // 1000 if isinstance(data.get("ts"), (int, float)) and data["ts"] > 0 else int(time.time())
        link = env.db.execute("SELECT chat_id FROM group_links WHERE zca_thread_id = ?", (thread,)).fetchone()
        if not link and not (state["bot_name"] and state["bot_name"] in text):
            # Tài khoản phụ còn ở nhóm khác không có bot: không lưu. Nhóm chưa ghép chỉ giữ tin nhắc tên bot
            # (đủ để ghép), và purge_old_messages xóa các tin chờ ghép đó sau UNLINKED_KEEP_SECONDS.
            return {"ok": True, "skipped": "unlinked"}
        chat_id = link["chat_id"] if link else f"zca:{thread}"
        dup = env.db.execute("SELECT sender_id FROM messages WHERE chat_id = ? AND text = ? AND ABS(ts - ?) <= ? LIMIT 1",
                             (chat_id, text, ts, LINK_WINDOW)).fetchone()
        if dup:  # tin @bot đã có từ webhook: nhân tiện ghép ID người gửi hai phía
            link_person(env.db, dup["sender_id"], str(data.get("sender_id") or ""), ts)
            env.db.commit()
            return {"ok": True, "duplicate": True}
        env.db.execute("INSERT INTO messages (chat_id, chat_type, sender_id, sender_name, text, ts) "
                       "VALUES (?, 'GROUP', ?, ?, ?, ?)",
                       (chat_id, f"zca:{data.get('sender_id') or ''}", str(data.get("sender_name") or "Thành viên")[:100],
                        text, ts))
        linked = None if link else try_link(env.db, text, ts)
        env.db.commit()
        if linked:
            log.info("Đã ghép nhóm %s với tài khoản phụ", linked)
        return {"ok": True, "chat_id": linked or chat_id}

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

        db = state["env"].db
        name = sender.get("display_name") or "Người dùng"
        if event == "message.text.received":
            text = (msg.get("text") or "").strip()
        elif event == "message.link.received":
            text = " ".join(p for p in (msg.get("text"), msg.get("title"), msg.get("description"),
                                        msg.get("link_url")) if p).strip()
        else:
            text = ""
        # Lưu mọi tin nhắn (kể cả ảnh/sticker/tệp dạng mô tả) để tóm tắt theo khoảng thời gian về sau
        stored = text or {
            "message.image.received": f"[gửi ảnh] {msg.get('caption') or ''}",
            "message.sticker.received": "[gửi sticker]",
            "message.voice.received": "[gửi tin nhắn thoại]",
            "message.file.received": f"[gửi tệp] {msg.get('file_name') or ''}",
        }.get(event, "").strip()
        if stored:
            date_ms = msg.get("date")
            db.execute(
                "INSERT INTO messages (chat_id, chat_type, sender_id, sender_name, text, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (chat_id, chat_type, str(sender.get("id") or ""), name, stored,
                 int(date_ms) // 1000 if isinstance(date_ms, (int, float)) and date_ms > 0 else int(time.time())))
            db.execute("UPDATE people SET display_name = ? WHERE sender_id = ?", (name, str(sender.get("id") or "")))
            if chat_type == "GROUP":
                # Tài khoản phụ (zca-js) có thể đã lưu chính tin này trước webhook: bỏ bản của nó, rồi thử ghép nhóm
                ts = int(date_ms) // 1000 if isinstance(date_ms, (int, float)) and date_ms > 0 else int(time.time())
                for zca in db.execute("SELECT sender_id FROM messages WHERE chat_id = ? AND sender_id LIKE 'zca:%' "
                                      "AND text = ? AND ABS(ts - ?) <= ?", (chat_id, stored, ts, LINK_WINDOW)).fetchall():
                    link_person(db, str(sender.get("id") or ""), zca["sender_id"][4:], ts)
                db.execute("DELETE FROM messages WHERE chat_id = ? AND sender_id LIKE 'zca:%' AND text = ? "
                           "AND ABS(ts - ?) <= ?", (chat_id, stored, ts, LINK_WINDOW))
                if not db.execute("SELECT 1 FROM group_links WHERE chat_id = ?", (chat_id,)).fetchone() \
                        and try_link(db, stored, ts):
                    log.info("Đã ghép nhóm %s với tài khoản phụ", chat_id)
            db.commit()
        if not text:
            # Ảnh/sticker/thoại/tệp: GLM text chưa đọc được. Chỉ báo trong chat 1-1 để khỏi làm phiền nhóm.
            if event in NON_TEXT_EVENTS and chat_type != "GROUP":
                background.add_task(send_text, chat_id, "Dạ hiện em mới đọc được tin nhắn chữ và liên kết thôi ạ.")
            return {"message": "Success"}

        if text.lower() in ("/reset", "/clear"):
            history.pop(chat_id, None)
            background.add_task(send_text, chat_id, "Dạ em đã xóa ngữ cảnh cuộc trò chuyện ạ.")
            return {"message": "Success"}

        turns = history.setdefault(chat_id, deque(maxlen=max(s.history_messages, 1)))
        turns.append({"role": "user", "content": f"{name}: {text}" if chat_type == "GROUP" else text})
        # Trong nhóm vẫn lưu tin nhắn làm ngữ cảnh, nhưng chỉ trả lời khi có từ kích hoạt (nếu đã cấu hình)
        if chat_type == "GROUP" and s.group_triggers and not any(t in text.lower() for t in s.group_triggers):
            return {"message": "Success"}
        background.add_task(reply, chat_id, chat_type, str(sender.get("id") or ""), name)
        return {"message": "Success"}

    return app
