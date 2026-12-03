"""Nhắc việc vào giờ bất kỳ, một lần hoặc định kỳ (hằng ngày, ngày làm việc, hằng tuần, hằng tháng)."""
from __future__ import annotations

import calendar
import logging
from datetime import datetime, timedelta

from ..core import SCHEMAS, VN_TZ, Ctx, Env, job, parse_ts, send, tool, when
from .chat import zca_action

log = logging.getLogger(__name__)

SCHEMAS += [
    """CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, chat_type TEXT NOT NULL,
        created_by TEXT, text TEXT NOT NULL, next_ts INTEGER NOT NULL, repeat TEXT NOT NULL DEFAULT 'none',
        anchor_day INTEGER, active INTEGER NOT NULL DEFAULT 1, created_ts INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders (active, next_ts)",
]
NATIVE_REPEAT = {"none": 0, "daily": 1, "weekly": 2, "monthly": 3}  # ReminderRepeatMode của zca-js (không có thứ 2-6)
REPEATS = {"none": "một lần", "daily": "hằng ngày", "weekdays": "thứ 2 đến thứ 6",
           "weekly": "hằng tuần", "monthly": "hằng tháng"}


@tool("create_reminder",
      "Đặt lời nhắc cho cuộc trò chuyện này vào giờ cụ thể, một lần hoặc lặp lại (vd '9h sáng mai nhắc Minh nộp "
      "báo cáo', '8h thứ 2 hàng tuần nhắc họp', 'ngày 5 hàng tháng nhắc đóng quỹ'). Khác lịch hẹn: không tự nhắc "
      "trước 3 tiếng mà nhắn đúng giờ đã đặt.",
      {"text": {"type": "string", "description": "Nội dung nhắc"},
       "time": {"type": "string", "description": "Lần nhắc đầu tiên, YYYY-MM-DD HH:MM giờ Việt Nam"},
       "repeat": {"type": "string", "enum": list(REPEATS), "description": "Mặc định none"}},
      ("text", "time"))
async def create_reminder(ctx: Ctx, args: dict) -> dict:
    first = parse_ts(args.get("time"))
    text = str(args.get("text") or "").strip()[:500]
    repeat = args.get("repeat") or "none"
    if first is None or not text or repeat not in REPEATS:
        return {"ok": False, "error": "Cần text, time dạng YYYY-MM-DD HH:MM, repeat thuộc " + ", ".join(REPEATS)}
    if first <= ctx.now_ts:
        return {"ok": False, "error": f"Thời điểm {when(first)} đã qua"}
    if repeat in NATIVE_REPEAT and await zca_action(ctx.env, ctx.chat_id, {
            "action": "reminder", "title": text, "start_ms": first * 1000, "repeat": NATIVE_REPEAT[repeat]}):
        return {"ok": True, "native": True, "text": text, "first": when(first), "repeat": REPEATS[repeat],
                "note": "Đã tạo nhắc hẹn gốc của Zalo: Zalo tự báo tới mọi thành viên đúng giờ."}
    cur = ctx.env.db.execute(
        "INSERT INTO reminders (chat_id, chat_type, created_by, text, next_ts, repeat, anchor_day, created_ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (ctx.chat_id, ctx.chat_type, ctx.sender_name, text, first, repeat,
         datetime.fromtimestamp(first, VN_TZ).day, ctx.now_ts))
    ctx.env.db.commit()
    return {"ok": True, "id": cur.lastrowid, "text": text, "first": when(first), "repeat": REPEATS[repeat]}


@tool("list_reminders", "Liệt kê các lời nhắc đang bật của cuộc trò chuyện này (kèm id để hủy).")
async def list_reminders(ctx: Ctx, args: dict) -> dict:
    rows = ctx.env.db.execute("SELECT * FROM reminders WHERE chat_id = ? AND active = 1 ORDER BY next_ts LIMIT 30",
                              (ctx.chat_id,)).fetchall()
    return {"ok": True, "reminders": [{"id": r["id"], "text": r["text"], "next": when(r["next_ts"]),
                                       "repeat": REPEATS[r["repeat"]], "created_by": r["created_by"]} for r in rows]}


@tool("cancel_reminder", "Tắt một lời nhắc theo id (lấy id từ list_reminders).", {"id": {"type": "integer"}}, ("id",))
async def cancel_reminder(ctx: Ctx, args: dict) -> dict:
    cur = ctx.env.db.execute("UPDATE reminders SET active = 0 WHERE id = ? AND chat_id = ? AND active = 1",
                             (args.get("id"), ctx.chat_id))
    ctx.env.db.commit()
    return {"ok": True, "id": args.get("id")} if cur.rowcount == 1 else \
        {"ok": False, "error": "Không tìm thấy lời nhắc này trong cuộc trò chuyện"}


@job
async def send_due_reminders(env: Env, now: datetime) -> None:
    now_ts = int(now.timestamp())
    for r in env.db.execute("SELECT * FROM reminders WHERE active = 1 AND next_ts <= ?", (now_ts,)).fetchall():
        text = f"🔔 Nhắc việc: {r['text']}" + (f"\n👤 {r['created_by']} đặt" if r["chat_type"] == "GROUP" else "") \
            + (f" · lặp {REPEATS[r['repeat']]}" if r["repeat"] != "none" else "")
        sent = await zca_action(env, r["chat_id"], {"action": "message", "text": text, "urgency": 1, "mention_all": True}) \
            or await send(env, r["chat_id"], text, markdown=False)
        if not sent and now_ts - r["next_ts"] < 3600:
            continue  # lỗi gửi: thử lại lượt sau, quá 1 tiếng thì bỏ lần này
        if r["repeat"] == "none":
            env.db.execute("UPDATE reminders SET active = 0 WHERE id = ?", (r["id"],))
        else:
            # Tính lần kế tiếp sau "bây giờ" (server tắt lâu thì bỏ qua các lần đã lỡ, chỉ nhắc 1 lần)
            d = datetime.fromtimestamp(r["next_ts"], VN_TZ)
            while d <= now:
                if r["repeat"] == "daily":
                    d += timedelta(days=1)
                elif r["repeat"] == "weekdays":
                    d += timedelta(days=3 if d.weekday() == 4 else 2 if d.weekday() == 5 else 1)
                elif r["repeat"] == "weekly":
                    d += timedelta(weeks=1)
                else:  # monthly: giữ ngày gốc, tháng thiếu ngày (vd 31) thì lấy ngày cuối tháng
                    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
                    d = d.replace(year=year, month=month,
                                  day=min(r["anchor_day"] or d.day, calendar.monthrange(year, month)[1]))
            env.db.execute("UPDATE reminders SET next_ts = ? WHERE id = ?", (int(d.timestamp()), r["id"]))
        env.db.commit()
        log.info("Đã nhắc việc #%s cho chat %s", r["id"], r["chat_id"])
