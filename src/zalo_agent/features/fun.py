"""Cho nhóm vui: quay số / chia đội / tung xu / xúc xắc (ngẫu nhiên thật), đố vui + bảng xếp hạng."""
from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timedelta

from ..core import SCHEMAS, VN_TZ, Ctx, Env, fold, llm_text, tool

SCHEMAS += [
    """CREATE TABLE IF NOT EXISTS quizzes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, question TEXT NOT NULL,
        answers TEXT NOT NULL, explanation TEXT, posted_ts INTEGER NOT NULL,
        solved_by TEXT, solved_ts INTEGER, closed INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS quiz_points (
        chat_id TEXT NOT NULL, person_id TEXT NOT NULL, name TEXT, quiz_id INTEGER, ts INTEGER NOT NULL)""",
]
RNG = secrets.SystemRandom()


@tool("randomize",
      "Bốc thăm/quay số NGẪU NHIÊN THẬT. BẮT BUỘC dùng tool này mỗi khi cần chọn ngẫu nhiên (chọn người trả tiền, "
      "chia đội, tung đồng xu, đổ xúc xắc, xáo thứ tự, chọn số), tuyệt đối không tự nghĩ ra kết quả.",
      {"action": {"type": "string", "enum": ["pick", "teams", "shuffle", "coin", "dice", "number"]},
       "items": {"type": "array", "items": {"type": "string"}, "description": "Danh sách cho pick/teams/shuffle"},
       "count": {"type": "integer", "description": "pick: số người/món cần chọn (mặc định 1); dice: số viên"},
       "teams": {"type": "integer", "description": "teams: số đội (mặc định 2)"},
       "min": {"type": "integer"}, "max": {"type": "integer", "description": "number: khoảng số; dice: số mặt"}},
      ("action",))
async def randomize(ctx: Ctx, args: dict) -> dict:
    action = args.get("action")
    items = [str(i).strip() for i in args.get("items") or [] if str(i).strip()]
    if action in ("pick", "teams", "shuffle") and len(items) < 2:
        return {"ok": False, "error": "Cần ít nhất 2 mục trong items"}
    if action == "pick":
        return {"ok": True, "picked": RNG.sample(items, max(1, min(int(args.get("count") or 1), len(items))))}
    if action == "teams":
        n = max(2, min(int(args.get("teams") or 2), len(items)))
        shuffled = RNG.sample(items, len(items))
        return {"ok": True, "teams": [shuffled[i::n] for i in range(n)]}
    if action == "shuffle":
        return {"ok": True, "order": RNG.sample(items, len(items))}
    if action == "coin":
        return {"ok": True, "coin": RNG.choice(["Sấp", "Ngửa"])}
    if action == "dice":
        sides = max(2, int(args.get("max") or 6))
        return {"ok": True, "dice": [RNG.randint(1, sides) for _ in range(max(1, min(int(args.get("count") or 1), 10)))]}
    if action == "number":
        lo, hi = int(args.get("min") or 1), int(args.get("max") or 100)
        return {"ok": True, "number": RNG.randint(min(lo, hi), max(lo, hi))}
    return {"ok": False, "error": "action không hợp lệ"}


async def new_quiz(env: Env, chat_id: str, now_ts: int) -> dict:
    """Đóng câu đố cũ (trả lại đáp án để công bố), nhờ GLM ra câu mới. Dùng cho start_quiz và đố vui hằng ngày."""
    db = env.db
    old = db.execute("SELECT * FROM quizzes WHERE chat_id = ? AND closed = 0 ORDER BY id DESC LIMIT 1",
                     (chat_id,)).fetchone()
    if old:
        db.execute("UPDATE quizzes SET closed = 1 WHERE id = ?", (old["id"],))
        db.commit()
    recent = [r["question"] for r in db.execute(
        "SELECT question FROM quizzes WHERE chat_id = ? ORDER BY id DESC LIMIT 30", (chat_id,))]
    raw = await llm_text(
        env, "Bạn ra câu đố vui cho một nhóm bạn Việt Nam. Chỉ trả về đúng một JSON object, không thêm chữ nào khác: "
             '{"question": "...", "answers": ["đáp án chính", "cách viết khác"...], "explanation": "giải thích ngắn"}. '
             "Câu đố ngắn gọn, có đúng một đáp án rõ ràng (1-4 từ hoặc một con số), chủ đề đa dạng: kiến thức chung, "
             "Việt Nam, đố mẹo, ẩm thực, phim ảnh, khoa học vui.",
        "Ra 1 câu đố mới, không trùng các câu đã ra:\n" + "\n".join(f"- {q}" for q in recent))
    match = re.search(r"\{.*\}", raw, re.S)
    try:
        data = json.loads(match.group(0)) if match else {}
    except json.JSONDecodeError:
        data = {}
    answers = [str(a).strip() for a in data.get("answers") or [] if str(a).strip()]
    previous = {"question": old["question"], "answer": json.loads(old["answers"])[0],
                "explanation": old["explanation"]} if old and not old["solved_by"] else None
    if not data.get("question") or not answers:
        return {"ok": False, "error": "Chưa ra được câu đố, thử lại sau", "previous_unsolved": previous}
    cur = db.execute("INSERT INTO quizzes (chat_id, question, answers, explanation, posted_ts) VALUES (?, ?, ?, ?, ?)",
                     (chat_id, str(data["question"]).strip(), json.dumps(answers, ensure_ascii=False),
                      str(data.get("explanation") or "").strip(), now_ts))
    db.commit()
    return {"ok": True, "id": cur.lastrowid, "question": str(data["question"]).strip(), "previous_unsolved": previous}


@tool("start_quiz",
      "Ra một câu đố vui mới cho cuộc trò chuyện (câu chưa ai giải sẽ được công bố đáp án). Gửi nguyên văn câu đố "
      "cho mọi người, KHÔNG tiết lộ đáp án. Ai @bot trả lời đúng đầu tiên được 1 điểm.")
async def start_quiz(ctx: Ctx, args: dict) -> dict:
    return await new_quiz(ctx.env, ctx.chat_id, ctx.now_ts)


@tool("answer_quiz",
      "Chấm câu trả lời của NGƯỜI VỪA NHẮN cho câu đố đang mở. Gọi khi họ đưa ra đáp án (vd 'đáp án là Hà Nội'). "
      "Sai thì không tiết lộ đáp án.",
      {"answer": {"type": "string"}}, ("answer",))
async def answer_quiz(ctx: Ctx, args: dict) -> dict:
    db = ctx.env.db
    quiz = db.execute("SELECT * FROM quizzes WHERE chat_id = ? AND closed = 0 ORDER BY id DESC LIMIT 1",
                      (ctx.chat_id,)).fetchone()
    if not quiz:
        return {"ok": False, "error": "Không có câu đố nào đang mở, @bot 'đố đi' để ra câu mới"}
    guess = f" {fold(args.get('answer'))} "
    if not any(fold(a) and f" {fold(a)} " in guess for a in json.loads(quiz["answers"])):
        return {"ok": True, "correct": False, "question": quiz["question"]}
    db.execute("UPDATE quizzes SET closed = 1, solved_by = ?, solved_ts = ? WHERE id = ?",
               (ctx.sender_name, ctx.now_ts, quiz["id"]))
    db.execute("INSERT INTO quiz_points (chat_id, person_id, name, quiz_id, ts) VALUES (?, ?, ?, ?, ?)",
               (ctx.chat_id, ctx.sender_id or ctx.sender_name, ctx.sender_name, quiz["id"], ctx.now_ts))
    db.commit()
    return {"ok": True, "correct": True, "winner": ctx.sender_name, "answer": json.loads(quiz["answers"])[0],
            "explanation": quiz["explanation"], "leaderboard": leaderboard(db, ctx.chat_id, "week", ctx.now_ts)}


def leaderboard(db, chat_id: str, period: str, now_ts: int) -> list[dict]:
    now = datetime.fromtimestamp(now_ts, VN_TZ)
    start = {"week": (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0),
             "month": now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)}.get(period)
    rows = db.execute("SELECT person_id, MAX(name) name, COUNT(*) points FROM quiz_points WHERE chat_id = ? AND ts >= ? "
                      "GROUP BY person_id ORDER BY points DESC, MIN(ts) LIMIT 10",
                      (chat_id, int(start.timestamp()) if start else 0)).fetchall()
    return [{"rank": i + 1, "name": r["name"], "points": r["points"]} for i, r in enumerate(rows)]


@tool("quiz_leaderboard", "Bảng xếp hạng đố vui của cuộc trò chuyện.",
      {"period": {"type": "string", "enum": ["week", "month", "all"], "description": "Mặc định week"}})
async def quiz_leaderboard(ctx: Ctx, args: dict) -> dict:
    period = args.get("period") if args.get("period") in ("week", "month", "all") else "week"
    return {"ok": True, "period": period, "leaderboard": leaderboard(ctx.env.db, ctx.chat_id, period, ctx.now_ts)}
