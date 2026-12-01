"""Sinh nhật: lưu ngày sinh theo nhóm, nhắc cả nhóm tối hôm trước (20:00), chúc mừng đúng ngày (08:00)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from ..core import SCHEMAS, VN_TZ, Ctx, Env, due_daily, job, llm_text, send, tool
from ..zalo import zalo_call
from .chat import STICKERS

SCHEMAS.append("""CREATE TABLE IF NOT EXISTS birthdays (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, person_id TEXT, name TEXT NOT NULL,
    day INTEGER NOT NULL, month INTEGER NOT NULL, year INTEGER, created_by TEXT, created_ts INTEGER NOT NULL,
    UNIQUE (chat_id, name))""")
WISH_TIME = "08:00"
EVE_TIME = "20:00"


@tool("set_birthday",
      "Lưu ngày sinh nhật trong cuộc trò chuyện này. Bỏ trống name = sinh nhật của chính người vừa nhắn. "
      "Bot sẽ nhắc cả nhóm tối hôm trước và chúc mừng sáng hôm đó.",
      {"date": {"type": "string", "description": "DD/MM hoặc DD/MM/YYYY"},
       "name": {"type": "string", "description": "Tên người có sinh nhật, bỏ trống = người vừa nhắn"}},
      ("date",))
async def set_birthday(ctx: Ctx, args: dict) -> dict:
    m = re.fullmatch(r"\s*(\d{1,2})[/\-.](\d{1,2})(?:[/\-.](\d{4}))?\s*", str(args.get("date") or ""))
    if not m:
        return {"ok": False, "error": "date phải dạng DD/MM hoặc DD/MM/YYYY"}
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else None
    try:
        datetime(year or 2024, month, day)  # 2024 là năm nhuận: cho phép 29/02
    except ValueError:
        return {"ok": False, "error": "Ngày không hợp lệ"}
    name = str(args.get("name") or "").strip()[:60]
    self_ = not name or name == ctx.sender_name
    ctx.env.db.execute(
        "INSERT INTO birthdays (chat_id, person_id, name, day, month, year, created_by, created_ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, name) DO UPDATE SET day = excluded.day, "
        "month = excluded.month, year = excluded.year, person_id = COALESCE(excluded.person_id, person_id)",
        (ctx.chat_id, ctx.sender_id if self_ else None, ctx.sender_name if self_ else name, day, month, year,
         ctx.sender_name, ctx.now_ts))
    ctx.env.db.commit()
    return {"ok": True, "name": ctx.sender_name if self_ else name, "date": f"{day:02d}/{month:02d}"
            + (f"/{year}" if year else "")}


@tool("list_birthdays", "Liệt kê sinh nhật đã lưu của cuộc trò chuyện, sắp xếp theo ngày gần nhất sắp tới.")
async def list_birthdays(ctx: Ctx, args: dict) -> dict:
    today = datetime.fromtimestamp(ctx.now_ts, VN_TZ).date()
    rows = ctx.env.db.execute("SELECT * FROM birthdays WHERE chat_id = ?", (ctx.chat_id,)).fetchall()

    def days_until(r) -> int:
        for year in (today.year, today.year + 1):
            try:
                d = date(year, r["month"], r["day"])
            except ValueError:  # 29/02 năm không nhuận
                d = date(year, 2, 28)
            if d >= today:
                return (d - today).days
        return 366

    return {"ok": True, "birthdays": [
        {"id": r["id"], "name": r["name"], "date": f"{r['day']:02d}/{r['month']:02d}", "days_left": days_until(r)}
        for r in sorted(rows, key=days_until)]}


@tool("delete_birthday", "Xóa một sinh nhật đã lưu theo id (lấy từ list_birthdays).", {"id": {"type": "integer"}},
      ("id",))
async def delete_birthday(ctx: Ctx, args: dict) -> dict:
    cur = ctx.env.db.execute("DELETE FROM birthdays WHERE id = ? AND chat_id = ?", (args.get("id"), ctx.chat_id))
    ctx.env.db.commit()
    return {"ok": cur.rowcount == 1}


@job
async def birthday_wishes(env: Env, now: datetime) -> None:
    tomorrow = now + timedelta(days=1)
    for r in env.db.execute("SELECT * FROM birthdays WHERE (day = ? AND month = ?) OR (day = ? AND month = ?)",
                            (now.day, now.month, tomorrow.day, tomorrow.month)).fetchall():
        if (r["day"], r["month"]) == (now.day, now.month) and due_daily(env, r["chat_id"], f"bday:{r['id']}",
                                                                        WISH_TIME, now):
            age = f", tròn {now.year - r['year']} tuổi" if r["year"] else ""
            wish = await llm_text(
                env, "Bạn là trợ lý vui tính, lễ phép trong nhóm chat Zalo, xưng 'em', gọi 'anh/chị'. Viết lời "
                     "chúc mừng sinh nhật ngắn (3-5 câu), dí dỏm, ấm áp, có emoji, không dùng bảng.",
                f"Hôm nay là sinh nhật {r['name']}{age}. Viết lời chúc gửi cả nhóm cùng chúc mừng.")
            await send(env, r["chat_id"], wish or f"🎂🎉 Chúc mừng sinh nhật anh/chị {r['name']}{age}! Chúc anh/chị "
                                                 "tuổi mới thật nhiều sức khỏe, niềm vui và thành công ạ! 🥳")
            await zalo_call(env.client, env.s.zalo_token, "sendSticker",
                            {"chat_id": r["chat_id"], "sticker": STICKERS["duoc_do"][0]})
        elif (r["day"], r["month"]) == (tomorrow.day, tomorrow.month) and due_daily(
                env, r["chat_id"], f"bday-eve:{r['id']}", EVE_TIME, now):
            await send(env, r["chat_id"], f"🎈 Psst… mai ({r['day']:02d}/{r['month']:02d}) là sinh nhật "
                                          f"{r['name']} đó các anh chị ơi! Chuẩn bị quà với lời chúc nha 🎁",
                       markdown=False)
