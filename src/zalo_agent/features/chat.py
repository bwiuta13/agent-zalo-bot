"""Tóm tắt tin nhắn đã lưu, xưng hô theo từng người tự báo, gửi sticker; dọn tin nhắn quá hạn."""
from __future__ import annotations

import logging
from datetime import datetime

import httpx

from ..core import SCHEMAS, Ctx, Env, VN_TZ, job, parse_ts, tool, when

log = logging.getLogger(__name__)

SCHEMAS += [
    """CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL, chat_type TEXT NOT NULL,
        sender_id TEXT, sender_name TEXT, is_bot INTEGER NOT NULL DEFAULT 0,
        text TEXT NOT NULL, ts INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages (chat_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages (ts)",
    # Zalo Bot API không cho biết giới tính: mỗi người tự báo cách muốn được gọi, lưu theo from.id
    """CREATE TABLE IF NOT EXISTS people (
        sender_id TEXT PRIMARY KEY, display_name TEXT,
        pronoun TEXT NOT NULL, call_name TEXT, updated_ts INTEGER NOT NULL)""",
]
SCHEMAS.append(
    # Ghép ID nhóm của zca-js (tài khoản phụ) với chat.id của Zalo Bot: hai hệ ID khác nhau cho cùng một nhóm
    "CREATE TABLE IF NOT EXISTS group_links (zca_thread_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, "
    "linked_ts INTEGER NOT NULL)")
LINK_WINDOW = 120  # giây: cùng một tin @bot đến từ webhook và từ tài khoản phụ lệch nhau tối đa bấy nhiêu
UNLINKED_KEEP_SECONDS = 600  # tin nhắc bot của nhóm chưa ghép chỉ giữ 10 phút để chờ ghép


def try_link(db, text: str, ts: int) -> str | None:
    """Ghép nhóm khi cùng một tin (thường là tin @bot) có ở cả nhóm chưa ghép 'zca:<id>' và nhóm của bot.

    Ghép xong thì chuyển các tin đã lưu của 'zca:<id>' sang chat.id của bot và bỏ bản trùng.
    """
    pair = db.execute(
        "SELECT z.chat_id zc, b.chat_id bc FROM messages z JOIN messages b ON b.text = z.text "
        "AND ABS(b.ts - z.ts) <= ? WHERE z.chat_id LIKE 'zca:%' AND b.chat_type = 'GROUP' "
        "AND b.chat_id NOT LIKE 'zca:%' AND z.text = ? AND ABS(z.ts - ?) <= ? LIMIT 1",
        (LINK_WINDOW, text, ts, LINK_WINDOW)).fetchone()
    if not pair:
        return None
    db.execute("INSERT OR REPLACE INTO group_links (zca_thread_id, chat_id, linked_ts) VALUES (?, ?, ?)",
               (pair["zc"][4:], pair["bc"], ts))
    db.execute("UPDATE messages SET chat_id = ? WHERE chat_id = ?", (pair["bc"], pair["zc"]))
    db.execute("DELETE FROM messages WHERE chat_id = ? AND sender_id LIKE 'zca:%' AND EXISTS (SELECT 1 FROM messages b "
               "WHERE b.chat_id = messages.chat_id AND COALESCE(b.sender_id, '') NOT LIKE 'zca:%' "
               "AND b.text = messages.text AND ABS(b.ts - messages.ts) <= ?)", (pair["bc"], LINK_WINDOW))
    return pair["bc"]


SCHEMAS.append(
    # Zalo Bot (from.id) và tài khoản phụ (uid zca-js) dùng ID người dùng khác nhau: ghép qua cùng một tin @bot
    "CREATE TABLE IF NOT EXISTS person_links (bot_sender_id TEXT PRIMARY KEY, zca_uid TEXT NOT NULL, linked_ts INTEGER)")


def link_person(db, bot_sender_id: str | None, zca_uid: str | None, ts: int) -> None:
    if bot_sender_id and zca_uid and not bot_sender_id.startswith("zca:"):
        db.execute("INSERT OR REPLACE INTO person_links (bot_sender_id, zca_uid, linked_ts) VALUES (?, ?, ?)",
                   (bot_sender_id, zca_uid, ts))


async def zca_action(env: Env, chat_id: str, payload: dict) -> dict | None:
    """Nhờ tài khoản phụ (listener) làm một việc gốc của Zalo trong nhóm đã ghép: bình chọn, nhắc hẹn, ghi chú,
    tin quan trọng/khẩn cấp kèm @All. Trả None khi không làm được (nhóm chưa ghép, listener tắt hoặc lỗi)
    để nơi gọi dùng cách cũ."""
    if not env.s.listener_action_url or not env.s.ingest_secret:
        return None
    row = env.db.execute("SELECT zca_thread_id FROM group_links WHERE chat_id = ?", (chat_id,)).fetchone()
    if not row:
        return None
    try:
        resp = await env.client.post(env.s.listener_action_url, timeout=20, headers={"x-ingest-secret": env.s.ingest_secret},
                                     json={**payload, "thread_id": row["zca_thread_id"]})
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Listener %s lỗi kết nối: %s", payload.get("action"), type(e).__name__)
        return None
    if not isinstance(data, dict) or not data.get("ok"):
        log.warning("Listener %s thất bại: %s", payload.get("action"), (data or {}).get("error") if isinstance(data, dict) else data)
        return None
    return data


@tool("send_announcement",
      "Gửi một thông báo vào nhóm bằng tài khoản phụ, có thể đánh dấu QUAN TRỌNG/KHẨN CẤP và tag @All (báo cả người "
      "tắt thông báo nhóm). Chỉ dùng khi người dùng nhờ thông báo cho cả nhóm, không dùng để trả lời thường.",
      {"text": {"type": "string"},
       "level": {"type": "string", "enum": ["normal", "important", "urgent"], "description": "Mặc định important"},
       "mention_all": {"type": "boolean", "description": "Tag @All, mặc định true"}},
      ("text",))
async def send_announcement(ctx: Ctx, args: dict) -> dict:
    text = str(args.get("text") or "").strip()[:1800]
    if not text:
        return {"ok": False, "error": "Cần text"}
    level = {"normal": 0, "important": 1, "urgent": 2}.get(args.get("level") or "important", 1)
    done = await zca_action(ctx.env, ctx.chat_id, {"action": "message", "text": text, "urgency": level,
                                                   "mention_all": args.get("mention_all") is not False})
    if not done:
        return {"ok": False, "error": "Nhóm chưa có tài khoản phụ hoạt động nên không gắn @All/khẩn cấp được. "
                                      "Em có thể nhắn thông báo thường trong câu trả lời."}
    return {"ok": True, "note": "Đã gửi thông báo bằng tài khoản phụ, không cần nhắc lại nội dung."}


MAX_SUMMARY_MESSAGES = 600  # giới hạn số tin / độ dài trả cho GLM mỗi lần get_messages
MAX_SUMMARY_CHARS = 60000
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


@tool("get_messages",
      "Lấy các tin nhắn đã lưu của cuộc trò chuyện này trong một khoảng thời gian, dùng để tóm tắt. "
      "Tự quy đổi 'hôm nay', '3 tiếng qua', 'từ sáng'... sang mốc cụ thể.",
      {"start_time": {"type": "string", "description": "Từ thời điểm (giờ Việt Nam), dạng YYYY-MM-DD HH:MM"},
       "end_time": {"type": "string", "description": "Đến thời điểm, dạng YYYY-MM-DD HH:MM; bỏ trống = bây giờ"}},
      ("start_time",))
async def get_messages(ctx: Ctx, args: dict) -> dict:
    start_ts = parse_ts(args.get("start_time"))
    end_ts = parse_ts(args.get("end_time")) if args.get("end_time") else ctx.now_ts
    if start_ts is None or end_ts is None:
        return {"ok": False, "error": "Cần start_time/end_time dạng YYYY-MM-DD HH:MM"}
    found = ctx.env.db.execute(
        "SELECT sender_name, is_bot, text, ts FROM messages "
        "WHERE chat_id = ? AND ts >= ? AND ts <= ? ORDER BY ts DESC, id DESC LIMIT ?",
        (ctx.chat_id, start_ts, end_ts, MAX_SUMMARY_MESSAGES + 1)).fetchall()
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
        result["note"] = "Quá nhiều tin nhắn, chỉ trả về phần mới nhất. Báo người dùng và gợi ý thu hẹp khoảng thời gian."
    return result


@tool("set_address",
      "Lưu cách NGƯỜI VỪA NHẮN muốn được gọi (chỉ áp dụng cho chính người đó, không đặt hộ người khác). "
      "CHỈ gọi khi họ NÓI RÕ muốn được gọi thế nào, ví dụ 'gọi anh là anh nhé', 'em là chị Lan', 'mình là nữ'. "
      "Việc họ tự xưng 'em'/'anh' trong câu bình thường (vd 'sinh nhật em 12/3') KHÔNG phải là yêu cầu đổi cách gọi. "
      "pronoun='anh/chị' để xóa và quay về cách gọi mặc định.",
      {"pronoun": {"type": "string", "enum": ["anh", "chị", "em", "cô", "chú", "bác", "ông", "bà", "anh/chị"],
                   "description": "Cách gọi người đó"},
       "name": {"type": "string", "description": "Tên họ muốn được gọi (ví dụ 'Lan'), bỏ trống = tên Zalo"}},
      ("pronoun",))
async def set_address(ctx: Ctx, args: dict) -> dict:
    db = ctx.env.db
    pronoun = str(args.get("pronoun") or "").strip().lower()
    call_name = str(args.get("name") or "").strip()[:50] or None
    if pronoun == "anh/chị":
        db.execute("DELETE FROM people WHERE sender_id = ?", (ctx.sender_id,))
        db.commit()
        return {"ok": True, "pronoun": "anh/chị (mặc định)"}
    if pronoun not in PRONOUNS or not ctx.sender_id:
        return {"ok": False, "error": f"Chỉ nhận: {', '.join(sorted(PRONOUNS))} hoặc anh/chị"}
    db.execute(
        "INSERT INTO people (sender_id, display_name, pronoun, call_name, updated_ts) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(sender_id) DO UPDATE SET display_name = excluded.display_name, pronoun = excluded.pronoun, "
        "call_name = excluded.call_name, updated_ts = excluded.updated_ts",
        (ctx.sender_id, ctx.sender_name, pronoun, call_name, ctx.now_ts))
    db.commit()
    return {"ok": True, "for": ctx.sender_name, "call": f"{pronoun} {call_name or ctx.sender_name}"}


@tool("send_sticker",
      "Gửi kèm 1 sticker Zalo ngay sau câu trả lời chữ, cho vui. Chỉ dùng khi thật hợp ngữ cảnh (chào hỏi, cảm "
      "ơn, chốt kèo, rủ ăn...), không phải lượt nào cũng gửi. Tối đa 1 sticker/lượt. Danh sách: "
      + "; ".join(f"{k} = {v[1]}" for k, v in STICKERS.items()),
      {"name": {"type": "string", "enum": list(STICKERS)}}, ("name",))
async def send_sticker(ctx: Ctx, args: dict) -> dict:
    if args.get("name") not in STICKERS:
        return {"ok": False, "error": f"Chỉ có: {', '.join(STICKERS)}"}
    if ctx.sticker:
        return {"ok": False, "error": "Mỗi lượt chỉ gửi 1 sticker"}
    ctx.sticker = args["name"]
    return {"ok": True, "note": "Sticker sẽ được gửi ngay sau câu trả lời chữ"}


@job
async def purge_old_messages(env: Env, now: datetime) -> None:
    env.db.execute("DELETE FROM messages WHERE ts < ?", (int(now.timestamp() - env.s.retention_days * 86400),))
    env.db.execute("DELETE FROM messages WHERE chat_id LIKE 'zca:%' AND ts < ?",
                   (int(now.timestamp()) - UNLINKED_KEEP_SECONDS,))
    env.db.commit()
