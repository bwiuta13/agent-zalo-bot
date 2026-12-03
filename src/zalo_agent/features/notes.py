"""Sổ tay nhóm: ghi nhớ thông tin dùng chung (wifi, số tài khoản quỹ, địa chỉ, link...) và tra cứu lại."""
from __future__ import annotations

from ..core import SCHEMAS, Ctx, fold, tool, when
from .chat import zca_action

SCHEMAS.append("""CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL,
    created_by TEXT, updated_ts INTEGER NOT NULL, UNIQUE (chat_id, title))""")


@tool("save_note",
      "Ghi nhớ một thông tin cho cuộc trò chuyện (vd 'ghi nhớ: pass wifi nhà Lan là abc123'). Trùng tiêu đề thì "
      "ghi đè nội dung mới.",
      {"title": {"type": "string", "description": "Tiêu đề ngắn để tra lại, vd 'wifi nhà Lan'"},
       "content": {"type": "string"}},
      ("title", "content"))
async def save_note(ctx: Ctx, args: dict) -> dict:
    title, content = str(args.get("title") or "").strip()[:100], str(args.get("content") or "").strip()[:2000]
    if not title or not content:
        return {"ok": False, "error": "Cần title và content"}
    ctx.env.db.execute(
        "INSERT INTO notes (chat_id, title, content, created_by, updated_ts) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(chat_id, title) DO UPDATE SET content = excluded.content, created_by = excluded.created_by, "
        "updated_ts = excluded.updated_ts", (ctx.chat_id, title, content, ctx.sender_name, ctx.now_ts))
    ctx.env.db.commit()
    return {"ok": True, "title": title}


@tool("find_notes",
      "Tra sổ tay của cuộc trò chuyện. Gọi khi ai hỏi thông tin có thể đã được ghi nhớ (wifi, tài khoản, địa chỉ...). "
      "Bỏ trống query = liệt kê tất cả.",
      {"query": {"type": "string"}})
async def find_notes(ctx: Ctx, args: dict) -> dict:
    rows = ctx.env.db.execute("SELECT * FROM notes WHERE chat_id = ? ORDER BY updated_ts DESC", (ctx.chat_id,)).fetchall()
    words = fold(args.get("query")).split()
    # Tìm không dấu: ghi chú khớp nhiều từ khóa hơn lên trước
    scored = sorted(((sum(w in fold(r["title"] + " " + r["content"]) for w in words), r) for r in rows),
                    key=lambda x: -x[0])
    hits = [r for score, r in scored if score or not words][:10]
    return {"ok": True, "notes": [{"id": r["id"], "title": r["title"], "content": r["content"],
                                   "by": r["created_by"], "updated": when(r["updated_ts"])} for r in hits]}


@tool("delete_note", "Xóa một ghi chú theo id (lấy từ find_notes).", {"id": {"type": "integer"}}, ("id",))
async def delete_note(ctx: Ctx, args: dict) -> dict:
    cur = ctx.env.db.execute("DELETE FROM notes WHERE id = ? AND chat_id = ?", (args.get("id"), ctx.chat_id))
    ctx.env.db.commit()
    return {"ok": cur.rowcount == 1}


@tool("create_group_note",
      "Tạo GHI CHÚ GỐC của Zalo trong nhóm (hiện ở mục ghi chú của nhóm, có thể ghim lên đầu) bằng tài khoản phụ. "
      "Dùng khi người dùng nói 'tạo ghi chú', 'ghim lên nhóm'. Muốn bot nhớ để tra lại sau thì dùng save_note.",
      {"text": {"type": "string"}, "pin": {"type": "boolean", "description": "Ghim lên đầu nhóm, mặc định true"}},
      ("text",))
async def create_group_note(ctx: Ctx, args: dict) -> dict:
    text = str(args.get("text") or "").strip()[:1000]
    if not text:
        return {"ok": False, "error": "Cần text"}
    if not await zca_action(ctx.env, ctx.chat_id, {"action": "note", "title": text, "pin": args.get("pin") is not False}):
        return {"ok": False, "error": "Nhóm chưa có tài khoản phụ hoạt động nên không tạo được ghi chú gốc. "
                                      "Có thể dùng save_note để bot ghi nhớ thay."}
    return {"ok": True, "pinned": args.get("pin") is not False}
