"""Lịch hẹn: lưu, xem, hủy, điểm danh (đi / không đi / chưa chắc); nhắc trước giờ hẹn REMINDER_HOURS_BEFORE."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from ..core import SCHEMAS, Ctx, Env, job, parse_ts, send, tool, when
from .chat import zca_action

log = logging.getLogger(__name__)

SCHEMAS += [
    """CREATE TABLE IF NOT EXISTS appointments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL, chat_type TEXT NOT NULL, created_by TEXT,
        title TEXT NOT NULL, place TEXT,
        start_ts INTEGER NOT NULL, remind_ts INTEGER NOT NULL,
        reminded INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0,
        created_ts INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_due ON appointments (reminded, cancelled, remind_ts)",
    """CREATE TABLE IF NOT EXISTS rsvps (
        appointment_id INTEGER NOT NULL, person_id TEXT NOT NULL, person_name TEXT,
        status TEXT NOT NULL, updated_ts INTEGER NOT NULL, PRIMARY KEY (appointment_id, person_id))""",
]
RSVP_LABELS = {"going": "✅ Đi", "not_going": "❌ Không đi", "maybe": "🤔 Chưa chắc"}


def rsvp_summary(db: sqlite3.Connection, appointment_id: int) -> str:
    rows = db.execute("SELECT person_name, status FROM rsvps WHERE appointment_id = ? ORDER BY updated_ts",
                      (appointment_id,)).fetchall()
    parts = []
    for status, label in RSVP_LABELS.items():
        names = [r["person_name"] for r in rows if r["status"] == status]
        if names:
            parts.append(f"{label} ({len(names)}): {', '.join(names)}")
    return "\n".join(parts)


@tool("create_appointment",
      "Lưu một lịch hẹn (đi chơi, gặp mặt, ăn uống...) cho cuộc trò chuyện này. Bot sẽ tự nhắn nhắc trước giờ "
      "hẹn. Chỉ gọi khi đã biết rõ ngày và giờ. Sau khi lưu, nhắc mọi người @bot 'em đi'/'em không đi' để điểm danh.",
      {"title": {"type": "string", "description": "Nội dung hẹn, ví dụ: Đi cà phê với Lan"},
       "start_time": {"type": "string", "description": "Giờ hẹn theo giờ Việt Nam, dạng YYYY-MM-DD HH:MM"},
       "place": {"type": "string", "description": "Địa điểm, bỏ trống nếu chưa có"}},
      ("title", "start_time"))
async def create_appointment(ctx: Ctx, args: dict) -> dict:
    db, s = ctx.env.db, ctx.env.s
    start_ts = parse_ts(args.get("start_time"))
    title = str(args.get("title") or "").strip()[:200]
    if start_ts is None or not title:
        return {"ok": False, "error": "Cần title và start_time dạng YYYY-MM-DD HH:MM"}
    if start_ts <= ctx.now_ts:
        return {"ok": False, "error": f"Giờ hẹn {when(start_ts)} đã qua"}
    remind_ts = start_ts - int(s.reminder_hours * 3600)
    cur = db.execute(
        "INSERT INTO appointments (chat_id, chat_type, created_by, title, place, start_ts, remind_ts, created_ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (ctx.chat_id, ctx.chat_type, ctx.sender_name, title,
         str(args.get("place") or "").strip()[:200] or None, start_ts, remind_ts, ctx.now_ts))
    db.commit()
    return {"ok": True, "id": cur.lastrowid, "title": title, "start": when(start_ts),
            "remind": "ngay bây giờ (còn dưới thời gian nhắc)" if remind_ts <= ctx.now_ts else when(remind_ts)}


@tool("list_appointments", "Liệt kê các lịch hẹn sắp tới của cuộc trò chuyện này (kèm id và danh sách điểm danh).")
async def list_appointments(ctx: Ctx, args: dict) -> dict:
    db = ctx.env.db
    rows = db.execute(
        "SELECT id, title, place, start_ts, created_by FROM appointments "
        "WHERE chat_id = ? AND cancelled = 0 AND start_ts > ? ORDER BY start_ts LIMIT 20",
        (ctx.chat_id, ctx.now_ts)).fetchall()
    return {"ok": True, "appointments": [
        {"id": r["id"], "title": r["title"], "place": r["place"], "start": when(r["start_ts"]),
         "created_by": r["created_by"], "rsvp": rsvp_summary(db, r["id"]) or "chưa ai điểm danh"} for r in rows]}


@tool("cancel_appointment", "Hủy một lịch hẹn theo id (lấy id từ list_appointments).",
      {"id": {"type": "integer"}}, ("id",))
async def cancel_appointment(ctx: Ctx, args: dict) -> dict:
    cur = ctx.env.db.execute("UPDATE appointments SET cancelled = 1 WHERE id = ? AND chat_id = ? AND cancelled = 0",
                             (args.get("id"), ctx.chat_id))
    ctx.env.db.commit()
    if cur.rowcount != 1:
        return {"ok": False, "error": "Không tìm thấy lịch hẹn này trong cuộc trò chuyện"}
    return {"ok": True, "id": args.get("id")}


@tool("rsvp_appointment",
      "Điểm danh cho NGƯỜI VỪA NHẮN: đi / không đi / chưa chắc. Gọi khi họ nói 'em đi', 'cho em 1 slot', "
      "'em bận rồi', 'để xem'... Bỏ trống id thì áp dụng cho lịch hẹn gần nhất sắp tới.",
      {"status": {"type": "string", "enum": list(RSVP_LABELS)},
       "id": {"type": "integer", "description": "id lịch hẹn, bỏ trống = lịch gần nhất"}},
      ("status",))
async def rsvp_appointment(ctx: Ctx, args: dict) -> dict:
    db = ctx.env.db
    if args.get("status") not in RSVP_LABELS:
        return {"ok": False, "error": "status phải là going, not_going hoặc maybe"}
    row = db.execute(
        "SELECT id, title, start_ts FROM appointments WHERE chat_id = ? AND cancelled = 0 AND start_ts > ? "
        + ("AND id = ? " if args.get("id") else "") + "ORDER BY start_ts LIMIT 1",
        (ctx.chat_id, ctx.now_ts, *([args["id"]] if args.get("id") else []))).fetchone()
    if not row:
        return {"ok": False, "error": "Không có lịch hẹn sắp tới nào trong cuộc trò chuyện này"}
    db.execute("INSERT INTO rsvps (appointment_id, person_id, person_name, status, updated_ts) VALUES (?, ?, ?, ?, ?) "
               "ON CONFLICT(appointment_id, person_id) DO UPDATE SET person_name = excluded.person_name, "
               "status = excluded.status, updated_ts = excluded.updated_ts",
               (row["id"], ctx.sender_id or ctx.sender_name, ctx.sender_name, args["status"], ctx.now_ts))
    db.commit()
    return {"ok": True, "appointment": row["title"], "start": when(row["start_ts"]),
            "rsvp": rsvp_summary(db, row["id"])}


@job
async def appointment_reminders(env: Env, now: datetime) -> None:
    now_ts = int(now.timestamp())
    due = env.db.execute(
        "SELECT * FROM appointments WHERE reminded = 0 AND cancelled = 0 AND remind_ts <= ? AND start_ts > ? "
        "ORDER BY start_ts", (now_ts, now_ts)).fetchall()
    for row in due:
        minutes = (row["start_ts"] - now_ts) // 60
        left = f"{minutes // 60} tiếng" + (f" {minutes % 60} phút" if minutes % 60 else "") \
            if minutes >= 60 else f"{max(minutes, 1)} phút"
        # Zalo Bot API không tag được (đã thử 01/12/2026). Nhóm có tài khoản phụ thì gửi bằng nó kèm @All + đánh dấu
        # quan trọng để báo cả người tắt thông báo nhóm; không được thì gửi bằng bot như cũ.
        rsvp = rsvp_summary(env.db, row["id"])
        text = (f"⏰ Nhắc lịch hẹn: {row['title']}\n"
                f"🕒 {when(row['start_ts'])} (còn khoảng {left})"
                + (f"\n📍 {row['place']}" if row["place"] else "")
                + (f"\n👤 Hẹn do {row['created_by']} đặt" if row["chat_type"] == "GROUP" else "")
                + (f"\n{rsvp}" if rsvp else ""))
        ok = await zca_action(env, row["chat_id"], {"action": "message", "text": text, "urgency": 1, "mention_all": True}) \
            or await send(env, row["chat_id"], text, markdown=False)
        # Gửi lỗi thì lượt sau thử lại, quá 1 tiếng vẫn lỗi (vd 422: bot bị xóa khỏi nhóm) thì bỏ; zalo_call đã log mã lỗi
        if ok or now_ts - row["remind_ts"] > 3600:
            env.db.execute("UPDATE appointments SET reminded = 1 WHERE id = ?", (row["id"],))
            env.db.commit()
            log.info("Đã nhắc lịch hẹn #%s cho chat %s", row["id"], row["chat_id"])
