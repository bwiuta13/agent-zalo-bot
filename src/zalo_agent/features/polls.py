"""Bình chọn trong nhóm: tạo, bỏ phiếu (mỗi người 1 phiếu, đổi được), xem kết quả, tự công bố khi hết hạn."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from ..core import SCHEMAS, Ctx, Env, fold, job, parse_ts, send, tool, when
from .chat import zca_action

SCHEMAS += [
    """CREATE TABLE IF NOT EXISTS polls (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, question TEXT NOT NULL,
        options TEXT NOT NULL, created_by TEXT, close_ts INTEGER NOT NULL,
        closed INTEGER NOT NULL DEFAULT 0, created_ts INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS poll_votes (
        poll_id INTEGER NOT NULL, voter_id TEXT NOT NULL, voter_name TEXT, option_idx INTEGER NOT NULL,
        updated_ts INTEGER NOT NULL, PRIMARY KEY (poll_id, voter_id))""",
]
DEFAULT_POLL_HOURS = 24


def poll_summary(db: sqlite3.Connection, poll: sqlite3.Row) -> dict:
    options = json.loads(poll["options"])
    votes = db.execute("SELECT voter_name, option_idx FROM poll_votes WHERE poll_id = ? ORDER BY updated_ts",
                       (poll["id"],)).fetchall()
    tally = [{"no": i + 1, "option": o, "votes": [v["voter_name"] for v in votes if v["option_idx"] == i]}
             for i, o in enumerate(options)]
    top = max((len(t["votes"]) for t in tally), default=0)
    lines = [f"🗳️ Bình chọn #{poll['id']}: {poll['question']}"] + [
        f"{t['no']}. {t['option']}: {len(t['votes'])} phiếu" + (f" ({', '.join(t['votes'])})" if t["votes"] else "")
        + (" 🏆" if top and len(t["votes"]) == top else "") for t in tally]
    winners = [t["option"] for t in tally if top and len(t["votes"]) == top]
    return {"id": poll["id"], "question": poll["question"], "closes": when(poll["close_ts"]),
            "closed": bool(poll["closed"]), "total_votes": len(votes), "leading": winners, "text": "\n".join(lines)}


def find_poll(ctx: Ctx, poll_id, open_only: bool) -> sqlite3.Row | None:
    return ctx.env.db.execute(
        "SELECT * FROM polls WHERE chat_id = ? " + ("AND closed = 0 " if open_only else "")
        + ("AND id = ? " if poll_id else "") + "ORDER BY id DESC LIMIT 1",
        (ctx.chat_id, *([poll_id] if poll_id else []))).fetchone()


@tool("create_poll",
      "Tạo bình chọn trong cuộc trò chuyện (vd 'tối nay ăn gì: phở, lẩu, nướng'). Mọi người @bot 'chọn 2' hoặc "
      "'chọn lẩu' để bỏ phiếu. Hết hạn bot tự công bố kết quả. Mặc định đóng sau 24 tiếng.",
      {"question": {"type": "string"},
       "options": {"type": "array", "items": {"type": "string"}, "description": "2 đến 10 lựa chọn"},
       "close_time": {"type": "string", "description": "Hạn chót YYYY-MM-DD HH:MM, bỏ trống = sau 24 tiếng"},
       "allow_multi": {"type": "boolean", "description": "Cho chọn nhiều đáp án"},
       "anonymous": {"type": "boolean", "description": "Ẩn danh người bình chọn"}},
      ("question", "options"))
async def create_poll(ctx: Ctx, args: dict) -> dict:
    options = [str(o).strip()[:100] for o in args.get("options") or [] if str(o).strip()]
    question = str(args.get("question") or "").strip()[:300]
    if not question or not 2 <= len(options) <= 10:
        return {"ok": False, "error": "Cần câu hỏi và 2 đến 10 lựa chọn"}
    close_ts = parse_ts(args.get("close_time")) if args.get("close_time") else ctx.now_ts + DEFAULT_POLL_HOURS * 3600
    if close_ts is None or close_ts <= ctx.now_ts:
        return {"ok": False, "error": "close_time phải là thời điểm trong tương lai, dạng YYYY-MM-DD HH:MM"}
    # Nhóm có tài khoản phụ: tạo bình chọn gốc của Zalo (mọi người bấm chọn trong app), không lưu bản của bot
    native = await zca_action(ctx.env, ctx.chat_id, {
        "action": "poll", "question": question, "options": options, "expired_ms": close_ts * 1000,
        "allow_multi": bool(args.get("allow_multi")), "anonymous": bool(args.get("anonymous"))})
    if native:
        return {"ok": True, "native": True, "question": question, "options": options, "closes": when(close_ts),
                "note": "Đã tạo bình chọn gốc của Zalo trong nhóm: mọi người bấm chọn trực tiếp, không cần @bot."}
    cur = ctx.env.db.execute(
        "INSERT INTO polls (chat_id, question, options, created_by, close_ts, created_ts) VALUES (?, ?, ?, ?, ?, ?)",
        (ctx.chat_id, question, json.dumps(options, ensure_ascii=False), ctx.sender_name, close_ts, ctx.now_ts))
    ctx.env.db.commit()
    return {"ok": True, **poll_summary(ctx.env.db, find_poll(ctx, cur.lastrowid, False)),
            "how_to_vote": "@bot chọn <số hoặc tên lựa chọn>"}


@tool("vote_poll",
      "Bỏ phiếu cho NGƯỜI VỪA NHẮN (mỗi người 1 phiếu, bỏ lại là đổi phiếu). Bỏ trống poll_id = bình chọn đang mở "
      "mới nhất.",
      {"choice": {"type": "string", "description": "Số thứ tự (1, 2...) hoặc tên lựa chọn"},
       "poll_id": {"type": "integer"}},
      ("choice",))
async def vote_poll(ctx: Ctx, args: dict) -> dict:
    poll = find_poll(ctx, args.get("poll_id"), True)
    if not poll:
        return {"ok": False, "error": "Không có bình chọn nào đang mở trong cuộc trò chuyện này"}
    options = json.loads(poll["options"])
    choice = str(args.get("choice") or "").strip()
    idx = int(choice) - 1 if choice.isdigit() else next(
        (i for i, o in enumerate(options) if fold(o) == fold(choice)),
        next((i for i, o in enumerate(options) if fold(choice) and fold(choice) in fold(o)), -1))
    if not 0 <= idx < len(options):
        return {"ok": False, "error": "Không khớp lựa chọn nào", "options": options}
    ctx.env.db.execute(
        "INSERT INTO poll_votes (poll_id, voter_id, voter_name, option_idx, updated_ts) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(poll_id, voter_id) DO UPDATE SET voter_name = excluded.voter_name, "
        "option_idx = excluded.option_idx, updated_ts = excluded.updated_ts",
        (poll["id"], ctx.sender_id or ctx.sender_name, ctx.sender_name, idx, ctx.now_ts))
    ctx.env.db.commit()
    return {"ok": True, "voted": options[idx], **poll_summary(ctx.env.db, poll)}


@tool("poll_results", "Xem kết quả bình chọn (bỏ trống poll_id = bình chọn mới nhất, kể cả đã đóng).",
      {"poll_id": {"type": "integer"}})
async def poll_results(ctx: Ctx, args: dict) -> dict:
    poll = find_poll(ctx, args.get("poll_id"), False)
    return {"ok": True, **poll_summary(ctx.env.db, poll)} if poll else {"ok": False, "error": "Chưa có bình chọn nào"}


@tool("close_poll", "Đóng bình chọn ngay và công bố kết quả (bỏ trống poll_id = bình chọn đang mở mới nhất).",
      {"poll_id": {"type": "integer"}})
async def close_poll(ctx: Ctx, args: dict) -> dict:
    poll = find_poll(ctx, args.get("poll_id"), True)
    if not poll:
        return {"ok": False, "error": "Không có bình chọn nào đang mở"}
    ctx.env.db.execute("UPDATE polls SET closed = 1 WHERE id = ?", (poll["id"],))
    ctx.env.db.commit()
    return {"ok": True, **poll_summary(ctx.env.db, find_poll(ctx, poll["id"], False))}


@job
async def close_due_polls(env: Env, now: datetime) -> None:
    for poll in env.db.execute("SELECT * FROM polls WHERE closed = 0 AND close_ts <= ?",
                               (int(now.timestamp()),)).fetchall():
        env.db.execute("UPDATE polls SET closed = 1 WHERE id = ?", (poll["id"],))
        env.db.commit()
        summary = poll_summary(env.db, env.db.execute("SELECT * FROM polls WHERE id = ?", (poll["id"],)).fetchone())
        verdict = (f"Chốt: {' / '.join(summary['leading'])} 🎉" if summary["total_votes"]
                   else "Chưa ai bỏ phiếu nên chưa chốt được ạ 😅")
        await send(env, poll["chat_id"], f"⏱️ Hết giờ bình chọn!\n{summary['text']}\n{verdict}", markdown=False)
