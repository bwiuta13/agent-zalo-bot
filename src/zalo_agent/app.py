"""FastAPI nhận webhook Zalo Bot, hỏi GLM và trả lời vào đúng cuộc trò chuyện (1-1 hoặc nhóm).

Zalo yêu cầu webhook trả 2xx thật nhanh (outcome webhook.err.unreachable khi chậm), nên route
/webhook chỉ kiểm tra secret, lọc sự kiện rồi đẩy việc gọi GLM + sendMessage sang BackgroundTasks.
Trong nhóm (chat_type GROUP, Beta), chat.id là ID nhóm: trả lời bằng chat.id chứ không phải from.id.

Lịch hẹn: GLM gọi tool create/list/cancel_appointment (function calling), lịch lưu trong SQLite.
Vòng remind_loop chạy nền, tới remind_ts (= giờ hẹn - REMINDER_HOURS_BEFORE) thì nhắn vào chat đã đặt.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import sqlite3
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse

from .zalo import Settings, load_settings, zalo_call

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
ZALO_TEXT_LIMIT = 1900  # sendMessage cho tối đa 2000 ký tự, chừa chỗ cho markup
SEEN_LIMIT = 2000
MAX_TOOL_ROUNDS = 4     # vòng cuối không gửi tools để GLM buộc trả lời bằng chữ
NON_TEXT_EVENTS = {"message.image.received", "message.sticker.received",
                   "message.voice.received", "message.file.received"}
LLM_ERROR_TEXT = "Dạ em xin lỗi, em đang mất kết nối tới AI, anh/chị thử lại sau ít phút giúp em ạ."
VN_TZ = timezone(timedelta(hours=7))  # Việt Nam không có giờ mùa hè
WEEKDAYS = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]
TOOLS = [
    {"type": "function", "function": {
        "name": "create_appointment",
        "description": "Lưu một lịch hẹn (đi chơi, gặp mặt, ăn uống...) cho cuộc trò chuyện này. "
                       "Bot sẽ tự nhắn nhắc trước giờ hẹn. Chỉ gọi khi đã biết rõ ngày và giờ.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Nội dung hẹn, ví dụ: Đi cà phê với Lan"},
            "start_time": {"type": "string", "description": "Giờ hẹn theo giờ Việt Nam, dạng YYYY-MM-DD HH:MM"},
            "place": {"type": "string", "description": "Địa điểm, bỏ trống nếu chưa có"}},
            "required": ["title", "start_time"]}}},
    {"type": "function", "function": {
        "name": "list_appointments",
        "description": "Liệt kê các lịch hẹn sắp tới của cuộc trò chuyện này (kèm id để hủy).",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "cancel_appointment",
        "description": "Hủy một lịch hẹn theo id (lấy id từ list_appointments).",
        "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}},
    {"type": "function", "function": {
        "name": "get_messages",
        "description": "Lấy các tin nhắn đã lưu của cuộc trò chuyện này trong một khoảng thời gian, "
                       "dùng để tóm tắt. Tự quy đổi 'hôm nay', '3 tiếng qua', 'từ sáng'... sang mốc cụ thể.",
        "parameters": {"type": "object", "properties": {
            "start_time": {"type": "string", "description": "Từ thời điểm (giờ Việt Nam), dạng YYYY-MM-DD HH:MM"},
            "end_time": {"type": "string", "description": "Đến thời điểm, dạng YYYY-MM-DD HH:MM; bỏ trống = bây giờ"}},
            "required": ["start_time"]}}},
    {"type": "function", "function": {
        "name": "set_address",
        "description": "Lưu cách NGƯỜI VỪA NHẮN muốn được gọi (chỉ áp dụng cho chính người đó, không đặt hộ người "
                       "khác). Gọi khi họ tự báo, ví dụ 'gọi anh là anh nhé', 'em là chị Lan', 'mình là nữ'. "
                       "pronoun='anh/chị' để xóa và quay về cách gọi mặc định.",
        "parameters": {"type": "object", "properties": {
            "pronoun": {"type": "string", "enum": ["anh", "chị", "em", "cô", "chú", "bác", "ông", "bà", "anh/chị"],
                        "description": "Cách gọi người đó"},
            "name": {"type": "string", "description": "Tên họ muốn được gọi (ví dụ 'Lan'), bỏ trống = tên Zalo"}},
            "required": ["pronoun"]}}},
]
PRONOUNS = {"anh", "chị", "em", "cô", "chú", "bác", "ông", "bà"}
# Bộ "Zapy Chuyện Thường Ngày" (miễn phí). Mã lấy từ https://stickers.zaloapp.com/oa/detail?cid=451a23c11f84f6daaf95
STICKERS = {
    "xin_chao": ("6075a81795527c0c2543", "Xin chào, vẫy tay vui vẻ"),
    "com_chua": ("15e6de84e3c10a9f53d0", "Cơm chưa? (hỏi ăn uống, rủ đi ăn)"),
    "toi_lien": ("3d03f761ca24237a7a35", "Tới liền (đang tới, nhận lời ngay)"),
    "dang_dau": ("815744357970902ec961", "Đang đâu á? (hỏi vị trí)"),
    "duoc_do": ("a96a6d08504db913e05c", "Được đó (đồng ý, khen ý hay)"),
    "done": ("2b4aec28d16d3833617c", "Done (xong việc, chốt)"),
    "cho_xiu": ("be7f781d4558ac06f549", "Chờ xíuuu (đợi một chút)"),
    "xin_anh": ("a09661f45cb1b5efeca0", "Xin ảnh đi (đòi xem ảnh)"),
    "sos": ("0766c704fa41131f4a50", "SOS (cứu với, gặp sự cố)"),
    "bao_xau": ("34cdf7afcaea23b47afb", "Báo xấu (có lỗi, tin không vui)"),
    "thu_gian": ("5c3b9e59a31c4a42130d", "Thư giãn, ngủ ngon, chill"),
    "de_tui": ("6fb9b2db8f9e66c03f8f", "Để tui lo (cứ yên tâm)"),
    "cam_on": ("2005fc67c122287c7133", "Cảm ơn nha (ôm trái tim)"),
    "lam_viec": ("8d4f522d6f688636df79", "Đang làm việc chăm chỉ"),
}
TOOLS.append({"type": "function", "function": {
    "name": "send_sticker",
    "description": "Gửi kèm 1 sticker Zalo ngay sau câu trả lời chữ, cho vui. Chỉ dùng khi thật hợp ngữ cảnh "
                   "(chào hỏi, cảm ơn, chốt kèo, rủ ăn...), không phải lượt nào cũng gửi. Tối đa 1 sticker/lượt. "
                   "Danh sách: " + "; ".join(f"{k} = {v[1]}" for k, v in STICKERS.items()),
    "parameters": {"type": "object", "properties": {"name": {"type": "string", "enum": list(STICKERS)}},
                   "required": ["name"]}}})
MAX_SUMMARY_MESSAGES = 600     # giới hạn số tin / độ dài trả cho GLM mỗi lần get_messages
MAX_SUMMARY_CHARS = 60000


def create_app(s: Settings | None = None) -> FastAPI:
    s = s or load_settings()
    state: dict = {}
    history: dict[str, deque] = {}       # chat.id -> các message gần nhất (role/content) gửi cho GLM
    locks: dict[str, asyncio.Lock] = {}  # mỗi cuộc trò chuyện trả lời lần lượt, giữ đúng thứ tự
    seen: dict[str, None] = {}           # message_id đã nhận, chống xử lý trùng khi Zalo gửi lại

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

    async def remind_loop() -> None:
        while True:
            try:
                now = int(time.time())
                due = state["db"].execute(
                    "SELECT * FROM appointments WHERE reminded = 0 AND cancelled = 0 "
                    "AND remind_ts <= ? AND start_ts > ? ORDER BY start_ts", (now, now)).fetchall()
                for row in due:
                    minutes = (row["start_ts"] - now) // 60
                    left = f"{minutes // 60} tiếng" + (f" {minutes % 60} phút" if minutes % 60 else "") \
                        if minutes >= 60 else f"{max(minutes, 1)} phút"
                    # Không thêm "@All": Zalo Bot API không có mention, đã thử mentions/entities/mention_all
                    # (01/12/2026) đều bị bỏ qua, "@All" chỉ hiện là chữ và không báo người tắt thông báo nhóm
                    text = (f"⏰ Nhắc lịch hẹn: {row['title']}\n"
                            f"🕒 {when(row['start_ts'])} (còn khoảng {left})"
                            + (f"\n📍 {row['place']}" if row["place"] else "")
                            + (f"\n👤 Hẹn do {row['created_by']} đặt" if row["chat_type"] == "GROUP" else ""))
                    res = await zalo_call(state["client"], s.zalo_token, "sendMessage",
                                          {"chat_id": row["chat_id"], "text": text})
                    # 410/422: chat_id không còn hợp lệ hoặc bot đã bị xóa khỏi nhóm, thử lại cũng vô ích
                    if res.get("ok") or res.get("error_code") in (410, 422):
                        state["db"].execute("UPDATE appointments SET reminded = 1 WHERE id = ?", (row["id"],))
                        state["db"].commit()
                        log.info("Đã nhắc lịch hẹn #%s cho chat %s", row["id"], row["chat_id"])
                state["db"].execute("DELETE FROM messages WHERE ts < ?", (now - int(s.retention_days * 86400),))
                state["db"].commit()
            except Exception:
                log.exception("Vòng nhắc lịch hẹn lỗi")
            await asyncio.sleep(s.reminder_interval)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if s.db_path != ":memory:":
            Path(s.db_path).parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(s.db_path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL, chat_type TEXT NOT NULL, created_by TEXT,
            title TEXT NOT NULL, place TEXT,
            start_ts INTEGER NOT NULL, remind_ts INTEGER NOT NULL,
            reminded INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0,
            created_ts INTEGER NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_due ON appointments (reminded, cancelled, remind_ts)")
        db.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL, chat_type TEXT NOT NULL,
            sender_id TEXT, sender_name TEXT, is_bot INTEGER NOT NULL DEFAULT 0,
            text TEXT NOT NULL, ts INTEGER NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages (chat_id, ts)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages (ts)")
        # Zalo Bot API không cho biết giới tính: mỗi người tự báo cách muốn được gọi, lưu theo from.id
        db.execute("""CREATE TABLE IF NOT EXISTS people (
            sender_id TEXT PRIMARY KEY, display_name TEXT,
            pronoun TEXT NOT NULL, call_name TEXT, updated_ts INTEGER NOT NULL)""")
        db.commit()
        async with httpx.AsyncClient() as client:
            state.update(db=db, client=client)
            reminder = asyncio.create_task(remind_loop())
            try:
                yield
            finally:
                reminder.cancel()
                db.close()

    app = FastAPI(title="Zalo GLM Agent", lifespan=lifespan)

    async def reply(chat_id: str, chat_type: str, sender_id: str, sender_name: str) -> None:
        client: httpx.AsyncClient = state["client"]
        db: sqlite3.Connection = state["db"]
        async with locks.setdefault(chat_id, asyncio.Lock()):
            await zalo_call(client, s.zalo_token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
            now = datetime.now(VN_TZ)
            system = (s.system_prompt or DEFAULT_SYSTEM_PROMPT) + (
                f"\n\nBây giờ là {WEEKDAYS[now.weekday()]}, {now:%d/%m/%Y %H:%M} (giờ Việt Nam). "
                "Khi người dùng hẹn đi chơi/gặp mặt, hãy lưu bằng create_appointment; nếu chưa rõ ngày hoặc "
                "giờ thì hỏi lại trước khi lưu. Tự quy đổi 'tối mai', 'thứ 7 này'... sang ngày cụ thể. "
                f"Bot sẽ tự nhắn nhắc trước giờ hẹn {s.reminder_hours:g} tiếng.\n"
                "Khi người dùng nhờ tóm tắt tin nhắn, gọi get_messages với khoảng thời gian họ cần (không nói rõ "
                "thì hiểu là hôm nay, từ 00:00 tới bây giờ). Tóm tắt theo chủ đề: ý chính, ai nói gì quan trọng, "
                "quyết định, việc cần làm, lịch hẹn. Bỏ qua tin nhắn của chính bot và yêu cầu tóm tắt. "
                f"Bot chỉ có tin nhắn nhận được từ khi bật webhook, lưu tối đa {s.retention_days:g} ngày.")
            if chat_type == "GROUP":
                system += ("\n\nĐây là nhóm chat nhiều người. Mỗi tin nhắn người dùng có dạng "
                           "\"Tên: nội dung\". Trả lời người vừa gọi em, gọi tên họ theo cách xưng hô đã lưu (nếu chưa có thì "
                           "kèm \"anh/chị\"); "
                           "khi nói với cả nhóm thì gọi là \"các anh chị\".\n"
                           "GIỚI HẠN QUAN TRỌNG: trong nhóm, Zalo chỉ chuyển cho em những tin nhắn có @nhắc tên bot. "
                           "Em KHÔNG nhận và KHÔNG lưu được các tin nhắn khác của thành viên. Không bao giờ nói là em "
                           "lưu hay đọc được tất cả tin nhắn trong nhóm. Khi tóm tắt nhóm, nói rõ ngay đầu câu trả lời "
                           "là em chỉ tóm tắt được các tin có @nhắc bot. Nếu có người hỏi vì sao em không thấy tin "
                           "của ai đó, giải thích đúng giới hạn này và gợi ý muốn em ghi nhận thì @nhắc bot trong tin.")
            system += (f"\n\nNgười vừa nhắn: {sender_name}. Nếu họ tự báo muốn được gọi thế nào (anh, chị, em, "
                       "cô, chú...; hoặc nói mình là nam/nữ) thì lưu bằng set_address. set_address chỉ áp dụng cho "
                       "chính người vừa nhắn; nếu họ nhờ đặt cách gọi cho người khác thì từ chối nhẹ nhàng và "
                       "mời người đó tự nhắn cho em.")
            known = db.execute(
                "SELECT display_name, pronoun, call_name FROM people WHERE sender_id = ? OR sender_id IN "
                "(SELECT DISTINCT sender_id FROM messages WHERE chat_id = ?)", (sender_id, chat_id)).fetchall()
            if known:
                system += ("\nCách xưng hô các thành viên đã tự báo, dùng đúng như sau (người được gọi là \"em\" "
                           "thì em xưng \"mình\" với họ):\n" + "\n".join(
                               f"- {r['display_name']}: gọi là \"{r['pronoun']} {r['call_name'] or r['display_name']}\""
                               for r in known))
            messages = [{"role": "system", "content": system}, *history[chat_id]]
            answer = ""
            sticker = None  # gửi sau câu trả lời chữ, tối đa 1 sticker mỗi lượt (mỗi sticker tính vào hạn mức tin)
            for round_no in range(MAX_TOOL_ROUNDS + 1):
                body = {"model": s.model, "temperature": 0.6, "max_tokens": 8000, "stream": False,
                        "messages": messages}
                if round_no < MAX_TOOL_ROUNDS:
                    body.update(tools=TOOLS, tool_choice="auto")
                try:
                    resp = await client.post(f"{s.base_url}/chat/completions", json=body, timeout=s.timeout,
                                             headers={"Authorization": f"Bearer {s.api_key}"})
                    resp.raise_for_status()
                    msg = resp.json()["choices"][0]["message"]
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
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = None
                    name = fn.get("name")
                    now_ts = int(time.time())
                    if not isinstance(args, dict):
                        result = {"ok": False, "error": "Tham số không phải JSON object"}
                    elif name == "create_appointment":
                        start_ts = parse_ts(args.get("start_time"))
                        title = str(args.get("title") or "").strip()[:200]
                        if start_ts is None or not title:
                            result = {"ok": False, "error": "Cần title và start_time dạng YYYY-MM-DD HH:MM"}
                        else:
                            remind_ts = start_ts - int(s.reminder_hours * 3600)
                            if start_ts <= now_ts:
                                result = {"ok": False, "error": f"Giờ hẹn {when(start_ts)} đã qua"}
                            else:
                                cur = db.execute(
                                    "INSERT INTO appointments (chat_id, chat_type, created_by, title, place, "
                                    "start_ts, remind_ts, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                    (chat_id, chat_type, sender_name, title,
                                     str(args.get("place") or "").strip()[:200] or None,
                                     start_ts, remind_ts, now_ts))
                                db.commit()
                                result = {"ok": True, "id": cur.lastrowid, "title": title, "start": when(start_ts),
                                          "remind": "ngay bây giờ (còn dưới thời gian nhắc)"
                                          if remind_ts <= now_ts else when(remind_ts)}
                    elif name == "list_appointments":
                        rows = db.execute(
                            "SELECT id, title, place, start_ts, created_by FROM appointments "
                            "WHERE chat_id = ? AND cancelled = 0 AND start_ts > ? ORDER BY start_ts LIMIT 20",
                            (chat_id, now_ts)).fetchall()
                        result = {"ok": True, "appointments": [
                            {"id": r["id"], "title": r["title"], "place": r["place"], "start": when(r["start_ts"]),
                             "created_by": r["created_by"]} for r in rows]}
                    elif name == "get_messages":
                        start_ts = parse_ts(args.get("start_time"))
                        end_ts = parse_ts(args.get("end_time")) if args.get("end_time") else now_ts
                        if start_ts is None or end_ts is None:
                            result = {"ok": False, "error": "Cần start_time/end_time dạng YYYY-MM-DD HH:MM"}
                        else:
                            found = db.execute(
                                "SELECT sender_name, is_bot, text, ts FROM messages "
                                "WHERE chat_id = ? AND ts >= ? AND ts <= ? ORDER BY ts DESC, id DESC LIMIT ?",
                                (chat_id, start_ts, end_ts, MAX_SUMMARY_MESSAGES + 1)).fetchall()
                            lines, size = [], 0
                            for r in found[:MAX_SUMMARY_MESSAGES]:  # lấy từ mới về cũ, quá giới hạn thì bỏ tin cũ
                                line = (f"[{datetime.fromtimestamp(r['ts'], VN_TZ):%d/%m %H:%M}] "
                                        f"{'Bot' if r['is_bot'] else r['sender_name']}: {r['text']}")
                                if size + len(line) > MAX_SUMMARY_CHARS:
                                    break
                                lines.append(line)
                                size += len(line) + 1
                            result = {"ok": True, "from": when(start_ts), "to": when(end_ts),
                                      "count": len(lines), "messages": "\n".join(reversed(lines))}
                            if len(lines) < len(found):
                                result["note"] = ("Quá nhiều tin nhắn, chỉ trả về phần mới nhất. "
                                                  "Báo người dùng và gợi ý thu hẹp khoảng thời gian.")
                    elif name == "send_sticker":
                        if args.get("name") not in STICKERS:
                            result = {"ok": False, "error": f"Chỉ có: {', '.join(STICKERS)}"}
                        elif sticker:
                            result = {"ok": False, "error": "Mỗi lượt chỉ gửi 1 sticker"}
                        else:
                            sticker = args["name"]
                            result = {"ok": True, "note": "Sticker sẽ được gửi ngay sau câu trả lời chữ"}
                    elif name == "set_address":
                        pronoun = str(args.get("pronoun") or "").strip().lower()
                        call_name = str(args.get("name") or "").strip()[:50] or None
                        if pronoun == "anh/chị":
                            db.execute("DELETE FROM people WHERE sender_id = ?", (sender_id,))
                            db.commit()
                            result = {"ok": True, "pronoun": "anh/chị (mặc định)"}
                        elif pronoun in PRONOUNS and sender_id:
                            db.execute(
                                "INSERT INTO people (sender_id, display_name, pronoun, call_name, updated_ts) "
                                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(sender_id) DO UPDATE SET display_name = "
                                "excluded.display_name, pronoun = excluded.pronoun, call_name = excluded.call_name, "
                                "updated_ts = excluded.updated_ts",
                                (sender_id, sender_name, pronoun, call_name, now_ts))
                            db.commit()
                            result = {"ok": True, "for": sender_name, "call": f"{pronoun} {call_name or sender_name}"}
                        else:
                            result = {"ok": False, "error": f"Chỉ nhận: {', '.join(sorted(PRONOUNS))} hoặc anh/chị"}
                    elif name == "cancel_appointment":
                        cur = db.execute("UPDATE appointments SET cancelled = 1 "
                                         "WHERE id = ? AND chat_id = ? AND cancelled = 0",
                                         (args.get("id"), chat_id))
                        db.commit()
                        result = {"ok": True, "id": args.get("id")} if cur.rowcount == 1 else \
                            {"ok": False, "error": "Không tìm thấy lịch hẹn này trong cuộc trò chuyện"}
                    else:
                        result = {"ok": False, "error": f"Không có tool {name}"}
                    log.info("Tool %s chat %s -> ok=%s", name, chat_id, result.get("ok"))
                    messages.append({"role": "tool", "tool_call_id": call.get("id") or "",
                                     "content": json.dumps(result, ensure_ascii=False)})
            if answer or sticker:
                record = (answer + (f"\n[gửi sticker: {STICKERS[sticker][1]}]" if sticker else "")).strip()
                history[chat_id].append({"role": "assistant", "content": record})
                db.execute("INSERT INTO messages (chat_id, chat_type, sender_name, is_bot, text, ts) "
                           "VALUES (?, ?, 'Bot', 1, ?, ?)", (chat_id, chat_type, record, int(time.time())))
                db.commit()
            text = answer or ("" if sticker else LLM_ERROR_TEXT)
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
            if sticker:
                await zalo_call(client, s.zalo_token, "sendSticker", {"chat_id": chat_id, "sticker": STICKERS[sticker][0]})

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
            state["db"].execute(
                "INSERT INTO messages (chat_id, chat_type, sender_id, sender_name, text, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (chat_id, chat_type, str(sender.get("id") or ""), name, stored,
                 int(date_ms) // 1000 if isinstance(date_ms, (int, float)) and date_ms > 0 else int(time.time())))
            state["db"].execute("UPDATE people SET display_name = ? WHERE sender_id = ?",
                                (name, str(sender.get("id") or "")))
            state["db"].commit()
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
