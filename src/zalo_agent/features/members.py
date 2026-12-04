"""Thành viên nhóm qua tài khoản phụ (zca-js): xem danh sách, kick (2 bước xác nhận), thêm lại người đã bị kick.

An toàn:
- Xem: ai trong nhóm cũng xem được.
- Kick / thêm: chỉ trưởng nhóm hoặc phó nhóm theo danh sách quản trị của chính Zalo. Người ra lệnh được nhận diện
  qua person_links (ghép from.id của Zalo Bot với uid zca-js bằng cùng một tin @bot), không tin vào tên tự xưng.
- Kick phải xác nhận ở một tin nhắn SAU (PENDING gắn với lượt trả lời đã đề xuất), không kick trưởng/phó nhóm
  và tài khoản phụ. Mọi lần kick/thêm ghi vào member_actions để "thêm lại" đúng người.
- Tài khoản phụ phải là trưởng/phó nhóm thì Zalo mới cho kick.
"""
from __future__ import annotations

import time

from ..core import SCHEMAS, Ctx, fold, tool, when
from ..zalo import zalo_call
from .chat import zca_action

SCHEMAS.append("""CREATE TABLE IF NOT EXISTS group_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, text TEXT NOT NULL, by_name TEXT, ts INTEGER NOT NULL)""")
SCHEMAS.append("""CREATE TABLE IF NOT EXISTS member_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, member_id TEXT NOT NULL, member_name TEXT,
    action TEXT NOT NULL, by_name TEXT, ts INTEGER NOT NULL)""")
CONFIRM_SECONDS = 300
PENDING: dict[tuple[str, str], dict] = {}  # (chat_id, uid người ra lệnh) -> lệnh kick đang chờ xác nhận


INFO_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}  # (db_path, chat_id) -> (thời điểm, thông tin nhóm)
INFO_TTL = 120


async def group_role(env, chat_id: str, sender_id: str, info: dict | None = None) -> tuple[str | None, str | None]:
    """(vai trò "trưởng nhóm"/"phó nhóm"/None, uid zca-js) của người nhắn, theo danh sách quản trị thật của Zalo.

    Người nhắn được nhận diện qua person_links (không tin tên tự xưng). info None = tự lấy, cache INFO_TTL giây.
    """
    if info is None:
        key = (env.s.db_path, chat_id)
        cached = INFO_CACHE.get(key)
        if cached and time.time() - cached[0] < INFO_TTL:
            info = cached[1]
        else:
            info = await zca_action(env, chat_id, {"action": "members"})
            if info:
                INFO_CACHE[key] = (time.time(), info)
    row = env.db.execute("SELECT zca_uid FROM person_links WHERE bot_sender_id = ?", (sender_id,)).fetchone()
    uid = row["zca_uid"] if row else None
    if not info or not uid:
        return None, uid
    return ("trưởng nhóm" if uid == info.get("creator_id") else
            "phó nhóm" if uid in (info.get("admin_ids") or []) else None), uid


@tool("list_members", "Xem danh sách thành viên nhóm (kèm ai là trưởng/phó nhóm). Ai cũng xem được.")
async def list_members(ctx: Ctx, args: dict) -> dict:
    info = await zca_action(ctx.env, ctx.chat_id, {"action": "members"})
    if not info:
        return {"ok": False, "error": "Nhóm chưa có tài khoản phụ hoạt động nên em chưa xem được danh sách thành viên."}
    role = lambda m: "trưởng nhóm" if m["id"] == info["creator_id"] else \
        "phó nhóm" if m["id"] in info["admin_ids"] else None  # noqa: E731
    return {"ok": True, "group": info["name"], "total": info["total"],
            "members": [{"name": m["name"], **({"role": role(m)} if role(m) else {})} for m in info["members"]]}


@tool("kick_member",
      "Mời một thành viên ra khỏi nhóm. CHỈ trưởng/phó nhóm được dùng. Luôn gọi 2 lần: lần 1 confirm=false để em "
      "xác định đúng người và hỏi lại; CHỈ khi người ra lệnh trả lời xác nhận ở tin nhắn sau mới gọi confirm=true. "
      "Không dùng khi người dùng chỉ nói đùa.",
      {"member": {"type": "string", "description": "Tên thành viên cần mời ra"},
       "confirm": {"type": "boolean", "description": "false = hỏi lại trước; true = đã được xác nhận"}},
      ("member",))
async def kick_member(ctx: Ctx, args: dict) -> dict:
    info = await zca_action(ctx.env, ctx.chat_id, {"action": "members"})
    if not info:
        return {"ok": False, "error": "Nhóm chưa có tài khoản phụ hoạt động nên không kick được."}
    role, me = await group_role(ctx.env, ctx.chat_id, ctx.sender_id, info)
    if not role:
        return {"ok": False, "error": "Chỉ trưởng nhóm hoặc phó nhóm mới được kick thành viên (hoặc em chưa xác minh "
                                      "được anh/chị, hãy thử lại sau vài giây)."}
    key, now = (ctx.chat_id, me), time.time()
    if args.get("confirm"):
        pending = PENDING.get(key)
        if not pending or now - pending["ts"] > CONFIRM_SECONDS or pending["turn"] == ctx.turn:
            return {"ok": False, "error": "Chưa có yêu cầu kick nào đang chờ xác nhận từ anh/chị (hoặc đã quá 5 phút). "
                                          "Hãy gọi lại với confirm=false để em hỏi lại."}
        target = pending["member"]
        done = await zca_action(ctx.env, ctx.chat_id, {"action": "kick", "member_id": target["id"]})
        PENDING.pop(key, None)
        if not done:
            return {"ok": False, "error": "Zalo không cho kick: tài khoản phụ cần là trưởng/phó nhóm."}
        ctx.env.db.execute("INSERT INTO member_actions (chat_id, member_id, member_name, action, by_name, ts) "
                           "VALUES (?, ?, ?, 'kick', ?, ?)", (ctx.chat_id, target["id"], target["name"],
                                                              ctx.sender_name, ctx.now_ts))
        ctx.env.db.commit()
        return {"ok": True, "kicked": target["name"]}
    want = fold(args.get("member"))
    exact = [m for m in info["members"] if fold(m["name"]) == want]
    matches = exact or [m for m in info["members"] if want and want in fold(m["name"])]
    if len(matches) != 1:
        return {"ok": False, "error": "Không xác định được đúng 1 người", "candidates": [m["name"] for m in matches][:10]}
    target = matches[0]
    me_bot = ((await zalo_call(ctx.env.client, ctx.env.s.zalo_token, "getMe")).get("result") or {}).get("display_name")
    if target["id"] in (info["creator_id"], info["me"], *info["admin_ids"]) or target["name"] == me_bot:
        return {"ok": False, "error": "Không kick trưởng nhóm, phó nhóm, chính bot hoặc tài khoản phụ của bot."}
    PENDING[key] = {"member": target, "turn": ctx.turn, "ts": now}
    return {"ok": True, "needs_confirmation": True, "member": target["name"],
            "ask": f"Hỏi lại người ra lệnh: có chắc mời {target['name']} ra khỏi nhóm không? (hiệu lực 5 phút)"}


@tool("add_member",
      "Thêm lại vào nhóm một người đã bị kick (theo nhật ký kick của bot). CHỈ trưởng/phó nhóm được dùng. "
      "Bỏ trống member = người bị kick gần nhất.",
      {"member": {"type": "string", "description": "Tên người cần thêm lại"}})
async def add_member(ctx: Ctx, args: dict) -> dict:
    info = await zca_action(ctx.env, ctx.chat_id, {"action": "members"})
    if not info:
        return {"ok": False, "error": "Nhóm chưa có tài khoản phụ hoạt động nên không thêm được."}
    if not (await group_role(ctx.env, ctx.chat_id, ctx.sender_id, info))[0]:
        return {"ok": False, "error": "Chỉ trưởng nhóm hoặc phó nhóm mới được thêm thành viên."}
    kicked = ctx.env.db.execute("SELECT member_id, member_name, ts FROM member_actions WHERE chat_id = ? "
                                "AND action = 'kick' ORDER BY ts DESC", (ctx.chat_id,)).fetchall()
    want = fold(args.get("member"))
    target = next((r for r in kicked if not want or want == fold(r["member_name"]) or want in fold(r["member_name"])), None)
    if not target:
        return {"ok": False, "error": "Không có ai tên vậy trong danh sách đã bị kick",
                "kicked": [r["member_name"] for r in kicked][:10]}
    if target["member_id"] in {m["id"] for m in info["members"]}:
        return {"ok": False, "error": f"{target['member_name']} đang ở trong nhóm rồi"}
    done = await zca_action(ctx.env, ctx.chat_id, {"action": "add", "member_id": target["member_id"]})
    if not done:
        return {"ok": False, "error": "Zalo không cho thêm (có thể người này chặn được mời vào nhóm, hoặc cần "
                                      "kết bạn với tài khoản phụ). Có thể gửi link mời nhóm cho họ."}
    ctx.env.db.execute("INSERT INTO member_actions (chat_id, member_id, member_name, action, by_name, ts) "
                       "VALUES (?, ?, ?, 'add', ?, ?)", (ctx.chat_id, target["member_id"], target["member_name"],
                                                         ctx.sender_name, ctx.now_ts))
    ctx.env.db.commit()
    return {"ok": True, "added": target["member_name"], "kicked_at": when(target["ts"])}


@tool("add_group_rule",
      "Lưu một QUY ĐỊNH lâu dài cho bot trong nhóm này (vd 'từ giờ trả lời ngắn gọn', 'không gửi sticker', 'gọi cả nhóm "
      "là các đồng chí'). CHỈ trưởng/phó nhóm. Gọi khi họ ra lệnh áp dụng từ nay về sau.",
      {"text": {"type": "string"}}, ("text",))
async def add_group_rule(ctx: Ctx, args: dict) -> dict:
    text = str(args.get("text") or "").strip()[:300]
    if not text:
        return {"ok": False, "error": "Cần nội dung quy định"}
    if not (await group_role(ctx.env, ctx.chat_id, ctx.sender_id))[0]:
        return {"ok": False, "error": "Chỉ trưởng nhóm hoặc phó nhóm mới đặt quy định cho bot."}
    cur = ctx.env.db.execute("INSERT INTO group_rules (chat_id, text, by_name, ts) VALUES (?, ?, ?, ?)",
                             (ctx.chat_id, text, ctx.sender_name, ctx.now_ts))
    ctx.env.db.commit()
    return {"ok": True, "id": cur.lastrowid, "rule": text}


@tool("list_group_rules", "Xem các quy định trưởng/phó nhóm đã đặt cho bot (kèm id).")
async def list_group_rules(ctx: Ctx, args: dict) -> dict:
    return {"ok": True, "rules": [{"id": r["id"], "rule": r["text"], "by": r["by_name"], "at": when(r["ts"])} for r in
                                  ctx.env.db.execute("SELECT * FROM group_rules WHERE chat_id = ? ORDER BY id",
                                                     (ctx.chat_id,))]}


@tool("delete_group_rule", "Bỏ một quy định theo id. CHỈ trưởng/phó nhóm.", {"id": {"type": "integer"}}, ("id",))
async def delete_group_rule(ctx: Ctx, args: dict) -> dict:
    if not (await group_role(ctx.env, ctx.chat_id, ctx.sender_id))[0]:
        return {"ok": False, "error": "Chỉ trưởng nhóm hoặc phó nhóm mới bỏ quy định."}
    cur = ctx.env.db.execute("DELETE FROM group_rules WHERE id = ? AND chat_id = ?", (args.get("id"), ctx.chat_id))
    ctx.env.db.commit()
    return {"ok": cur.rowcount == 1}
