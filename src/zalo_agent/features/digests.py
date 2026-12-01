"""Tin tự động theo lịch, bật/tắt riêng từng cuộc trò chuyện (mặc định tắt để không tốn hạn mức tin):
- Bản tin buổi sáng: thời tiết (Open-Meteo, miễn phí, không cần key) + việc trong ngày + lời chúc
- Tổng kết tuần: lịch hẹn, bình chọn, nhắc việc, bảng xếp hạng đố vui
- Đố vui hằng ngày
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta

import httpx

from ..core import SCHEMAS, VN_TZ, WEEKDAYS, Ctx, Env, due_daily, fold, job, llm_text, send, tool, when
from .fun import leaderboard, new_quiz
from .polls import poll_summary

log = logging.getLogger(__name__)

SCHEMAS.append("""CREATE TABLE IF NOT EXISTS chat_settings (
    chat_id TEXT PRIMARY KEY,
    morning_on INTEGER NOT NULL DEFAULT 0, morning_time TEXT NOT NULL DEFAULT '07:00',
    city TEXT, lat REAL, lon REAL,
    weekly_on INTEGER NOT NULL DEFAULT 0, weekly_day INTEGER NOT NULL DEFAULT 6, weekly_time TEXT NOT NULL DEFAULT '20:00',
    quiz_on INTEGER NOT NULL DEFAULT 0, quiz_time TEXT NOT NULL DEFAULT '12:00',
    updated_ts INTEGER NOT NULL)""")
DEFAULT_CITY = ("TP. Hồ Chí Minh", 10.82302, 106.62965)
WEATHER_CODES = {0: "trời quang ☀️", 1: "ít mây 🌤️", 2: "có mây ⛅", 3: "nhiều mây, u ám ☁️", 45: "sương mù 🌫️",
                 48: "sương mù 🌫️", 51: "mưa phùn nhẹ 🌦️", 53: "mưa phùn 🌦️", 55: "mưa phùn dày 🌧️",
                 61: "mưa nhỏ 🌧️", 63: "mưa vừa 🌧️", 65: "mưa to 🌧️", 80: "mưa rào nhẹ 🌦️", 81: "mưa rào 🌧️",
                 82: "mưa rào rất to ⛈️", 95: "dông ⛈️", 96: "dông kèm mưa đá ⛈️", 99: "dông kèm mưa đá ⛈️"}
SETTINGS_FIELDS = "morning_on, morning_time, city, lat, lon, weekly_on, weekly_day, weekly_time, quiz_on, quiz_time"


async def geocode(env: Env, place: str, province: str | None = None) -> tuple[str, float, float] | None:
    """Tên địa danh -> (tên, vĩ độ, kinh độ). Có province thì chỉ nhận kết quả thuộc đúng tỉnh/thành đó
    (vd "Phú Nhuận" + "Hồ Chí Minh" không bị lấy nhầm xã Phú Nhuận ở Đà Nẵng)."""
    try:
        resp = await env.client.get("https://geocoding-api.open-meteo.com/v1/search",
                                    params={"name": place, "count": 10, "language": "vi"}, timeout=15)
        hits = resp.json().get("results") or []
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Geocoding lỗi: %s", type(e).__name__)
        return None
    if province:
        # So khớp không dấu, bỏ khoảng trắng: "Hà Nội" ~ "Hanoi", "Hồ Chí Minh" ~ "Thành phố Hồ Chí Minh"
        want = fold(province).replace(" ", "").replace("thanhpho", "").replace("tinh", "")
        hits = [h for h in hits if want and want in fold(h.get("admin1", "") + " " + h.get("admin2", "")).replace(" ", "")]
    hit = next((h for h in hits if h.get("country_code") == "VN"), hits[0] if hits else None)
    return (hit["name"] + (f", {hit['admin1']}" if province and hit.get("admin1") else ""),
            hit["latitude"], hit["longitude"]) if hit else None


async def fetch_weather(env: Env, lat: float, lon: float, day: str | None = None) -> dict | None:
    """Thời tiết một ngày (mặc định hôm nay, tối đa 7 ngày tới). Hôm nay thì kèm số liệu lúc này."""
    try:
        resp = await env.client.get("https://api.open-meteo.com/v1/forecast", timeout=15, params={
            "latitude": lat, "longitude": lon, "timezone": "Asia/Ho_Chi_Minh",
            **({"start_date": day, "end_date": day} if day else {"forecast_days": 1}),
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,uv_index_max"})
        data = resp.json()
        cur, daily = data["current"], {k: v[0] for k, v in data["daily"].items()}
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
        log.warning("Lấy thời tiết lỗi: %s", type(e).__name__)
        return None
    today = not day or day == datetime.now(VN_TZ).strftime("%Y-%m-%d")
    return {**({"now_temp": cur["temperature_2m"], "feels_like": cur["apparent_temperature"],
                "humidity": cur["relative_humidity_2m"],
                "now": WEATHER_CODES.get(cur["weather_code"], "thời tiết thay đổi")} if today else {}),
            "date": daily.get("time"), "today" if today else "forecast": WEATHER_CODES.get(daily["weather_code"],
                                                                                            "thời tiết thay đổi"),
            "min": daily["temperature_2m_min"], "max": daily["temperature_2m_max"],
            "rain_chance": daily["precipitation_probability_max"], "uv_max": daily["uv_index_max"]}


def chat_settings(env: Env, chat_id: str) -> dict:
    row = env.db.execute(f"SELECT {SETTINGS_FIELDS} FROM chat_settings WHERE chat_id = ?", (chat_id,)).fetchone()
    data = dict(row) if row else {"morning_on": 0, "morning_time": "07:00", "city": None, "lat": None, "lon": None,
                                  "weekly_on": 0, "weekly_day": 6, "weekly_time": "20:00", "quiz_on": 0,
                                  "quiz_time": "12:00"}
    if not data["city"]:
        data["city"], data["lat"], data["lon"] = DEFAULT_CITY
    return data


@tool("get_weather",
      "Xem thời tiết một ngày (hôm nay hoặc tối đa 6 ngày tới) ở một nơi: thành phố, quận/huyện, phường... Bỏ trống "
      "place = nơi đã cài cho cuộc trò chuyện. Hỏi quận/huyện thì truyền thêm province để không nhầm nơi trùng tên. "
      "Nếu báo không tìm thấy (vd 'Quận 7'), gọi lại kèm lat/lon ước lượng của nơi đó.",
      {"place": {"type": "string", "description": "Tên nơi, vd 'Đà Lạt', 'Phú Nhuận', 'Cầu Giấy'"},
       "province": {"type": "string", "description": "Tỉnh/thành chứa nơi đó, vd 'Hồ Chí Minh', 'Hà Nội'"},
       "date": {"type": "string", "description": "YYYY-MM-DD, bỏ trống = hôm nay"},
       "lat": {"type": "number", "description": "Vĩ độ ước lượng, chỉ dùng khi không tìm thấy theo tên"},
       "lon": {"type": "number", "description": "Kinh độ ước lượng, chỉ dùng khi không tìm thấy theo tên"}})
async def get_weather(ctx: Ctx, args: dict) -> dict:
    today = datetime.fromtimestamp(ctx.now_ts, VN_TZ).date()
    day = None
    if args.get("date"):
        try:
            wanted = datetime.strptime(str(args["date"]).strip(), "%Y-%m-%d").date()
        except ValueError:
            return {"ok": False, "error": "date phải dạng YYYY-MM-DD"}
        if not 0 <= (wanted - today).days <= 6:
            return {"ok": False, "error": "Chỉ xem được từ hôm nay tới 6 ngày tới"}
        day = wanted.isoformat()
    name = str(args.get("place") or args.get("city") or "").strip()
    lat, lon = args.get("lat"), args.get("lon")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and -90 <= lat <= 90 and -180 <= lon <= 180:
        place, estimated = (name or "vị trí ước lượng", float(lat), float(lon)), True
    elif name:
        place, estimated = await geocode(ctx.env, name, str(args.get("province") or "") or None), False
        if not place:
            return {"ok": False, "error": "Không tìm thấy nơi này theo tên. Gọi lại kèm lat/lon ước lượng nếu biết."}
    else:
        cfg = chat_settings(ctx.env, ctx.chat_id)
        place, estimated = (cfg["city"], cfg["lat"], cfg["lon"]), False
    weather = await fetch_weather(ctx.env, place[1], place[2], day)
    if not weather:
        return {"ok": False, "error": "Chưa lấy được thời tiết"}
    # Thẻ thời tiết dựng sẵn bằng rich text của Zalo (parse_mode markdown: # tiêu đề, {big}, {red}/{orange}/{green})
    w, when_day = weather, datetime.strptime(day, "%Y-%m-%d") if day else datetime.fromtimestamp(ctx.now_ts, VN_TZ)
    rain, hi, uv = w["rain_chance"] or 0, w["max"], w["uv_max"] or 0
    color = lambda v, warn, bad: "red" if v >= bad else "orange" if v >= warn else "green"  # noqa: E731
    uv_label = "rất cao" if uv >= 8 else "cao" if uv >= 6 else "trung bình" if uv >= 3 else "thấp"
    lines = [f"# 📍 {place[0]}",
             f"{'Hôm nay' if not day else 'Dự báo'} {WEEKDAYS[when_day.weekday()]} {when_day:%d/%m}"
             + (" · toạ độ ước lượng" if estimated else ""), ""]
    if "now_temp" in w:
        lines += [f"{{big}}{w['now']} · {w['now_temp']:.0f}°C{{/big}}",
                  f"🥵 Cảm giác như **{w['feels_like']:.0f}°C** · 💧 Độ ẩm **{w['humidity']}%**"]
    else:
        lines.append(f"{{big}}{w['forecast']}{{/big}}")
    lines += [f"🌡️ Nhiệt độ: **{w['min']:.0f}°C → {{{color(hi, 32, 35)}}}{hi:.0f}°C{{/{color(hi, 32, 35)}}}**",
              f"☔ Khả năng mưa: **{{{color(rain, 40, 70)}}}{rain}%{{/{color(rain, 40, 70)}}}**",
              f"🔆 Chỉ số UV: **{{{color(uv, 6, 8)}}}{uv:.0f} ({uv_label}){{/{color(uv, 6, 8)}}}**"]
    ctx.cards.append("\n".join(lines))
    return {"ok": True, "place": place[0], **({"note": "toạ độ ước lượng"} if estimated else {}), **weather,
            "reply_rule": "Thẻ thời tiết đầy đủ số liệu đã được tự gửi ngay trước câu trả lời. Chỉ viết thêm 1-2 câu "
                          "ngắn, vui, có lời khuyên cụ thể (ô, áo mưa, kem chống nắng, áo khoác...). KHÔNG lặp lại "
                          "các con số trong thẻ."}


@tool("configure_chat",
      "Bật/tắt và hẹn giờ các tin tự động cho cuộc trò chuyện này: bản tin buổi sáng (thời tiết + việc trong ngày + "
      "lời chúc), tổng kết tuần, đố vui hằng ngày. Chỉ truyền các mục muốn đổi.",
      {"morning_bulletin": {"type": "boolean"}, "morning_time": {"type": "string", "description": "HH:MM"},
       "city": {"type": "string", "description": "Thành phố/quận lấy thời tiết"},
       "province": {"type": "string", "description": "Tỉnh/thành chứa city nếu city là quận/huyện"},
       "weekly_summary": {"type": "boolean"},
       "weekly_day": {"type": "integer", "description": "0=Thứ Hai ... 6=Chủ Nhật"},
       "weekly_time": {"type": "string", "description": "HH:MM"},
       "daily_quiz": {"type": "boolean"}, "quiz_time": {"type": "string", "description": "HH:MM"}})
async def configure_chat(ctx: Ctx, args: dict) -> dict:
    cfg = chat_settings(ctx.env, ctx.chat_id)
    for flag, key in (("morning_bulletin", "morning_on"), ("weekly_summary", "weekly_on"), ("daily_quiz", "quiz_on")):
        if args.get(flag) is not None:
            cfg[key] = 1 if args[flag] else 0
    for key in ("morning_time", "weekly_time", "quiz_time"):
        if args.get(key):
            m = re.fullmatch(r"\s*(\d{1,2})\s*[:hg]\s*(\d{0,2})\s*", str(args[key]))  # 7:30, 7h30, 7h
            if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
                return {"ok": False, "error": f"{key} phải dạng HH:MM"}
            cfg[key] = f"{int(m.group(1)):02d}:{int(m.group(2) or 0):02d}"
    if args.get("weekly_day") is not None:
        if not 0 <= int(args["weekly_day"]) <= 6:
            return {"ok": False, "error": "weekly_day từ 0 (Thứ Hai) đến 6 (Chủ Nhật)"}
        cfg["weekly_day"] = int(args["weekly_day"])
    if args.get("city"):
        place = await geocode(ctx.env, str(args["city"]), str(args.get("province") or "") or None)
        if not place:
            return {"ok": False, "error": "Không tìm thấy nơi này"}
        cfg["city"], cfg["lat"], cfg["lon"] = place
    fields = SETTINGS_FIELDS.split(", ")
    ctx.env.db.execute(
        f"INSERT INTO chat_settings (chat_id, {SETTINGS_FIELDS}, updated_ts) VALUES (?, {', '.join('?' * len(fields))}, ?) "
        f"ON CONFLICT(chat_id) DO UPDATE SET {', '.join(f'{f} = excluded.{f}' for f in fields)}, "
        "updated_ts = excluded.updated_ts", (ctx.chat_id, *[cfg[f] for f in fields], ctx.now_ts))
    ctx.env.db.commit()
    return {"ok": True, **describe(cfg)}


def describe(cfg: dict) -> dict:
    on = lambda v: "BẬT" if v else "tắt"  # noqa: E731
    return {"morning_bulletin": f"{on(cfg['morning_on'])} lúc {cfg['morning_time']} ({cfg['city']})",
            "weekly_summary": f"{on(cfg['weekly_on'])} {WEEKDAYS[cfg['weekly_day']]} lúc {cfg['weekly_time']}",
            "daily_quiz": f"{on(cfg['quiz_on'])} lúc {cfg['quiz_time']}",
            "note": "Mỗi tin tự động tính vào hạn mức tin nhắn hằng tháng của bot."}


@tool("get_chat_settings", "Xem các tin tự động đang bật/tắt của cuộc trò chuyện này.")
async def get_chat_settings(ctx: Ctx, args: dict) -> dict:
    return {"ok": True, **describe(chat_settings(ctx.env, ctx.chat_id))}


def agenda(env: Env, chat_id: str, start_ts: int, end_ts: int) -> dict:
    """Việc trong khoảng [start_ts, end_ts) của một chat: dùng cho bản tin sáng và tổng kết tuần."""
    db = env.db
    return {
        "appointments": [f"{when(r['start_ts'])}: {r['title']}" + (f" @ {r['place']}" if r["place"] else "")
                         for r in db.execute("SELECT * FROM appointments WHERE chat_id = ? AND cancelled = 0 AND "
                                             "start_ts >= ? AND start_ts < ? ORDER BY start_ts",
                                             (chat_id, start_ts, end_ts))],
        "reminders": [f"{when(r['next_ts'])}: {r['text']}" for r in db.execute(
            "SELECT * FROM reminders WHERE chat_id = ? AND active = 1 AND next_ts >= ? AND next_ts < ? ORDER BY next_ts",
            (chat_id, start_ts, end_ts))],
        "polls_closing": [f"{r['question']} (hạn {when(r['close_ts'])})" for r in db.execute(
            "SELECT * FROM polls WHERE chat_id = ? AND closed = 0 AND close_ts >= ? AND close_ts < ?",
            (chat_id, start_ts, end_ts))],
    }


@job
async def morning_bulletin(env: Env, now: datetime) -> None:
    for row in env.db.execute("SELECT chat_id FROM chat_settings WHERE morning_on = 1").fetchall():
        cfg = chat_settings(env, row["chat_id"])
        if not due_daily(env, row["chat_id"], "morning", cfg["morning_time"], now):
            continue
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        weather = await fetch_weather(env, cfg["lat"], cfg["lon"])
        todo = agenda(env, row["chat_id"], int(now.timestamp()), int((day_start + timedelta(days=1)).timestamp()))
        birthdays = [r["name"] for r in env.db.execute(
            "SELECT name FROM birthdays WHERE chat_id = ? AND day = ? AND month = ?", (row["chat_id"], now.day, now.month))]
        facts = {"hôm nay": f"{WEEKDAYS[now.weekday()]} {now:%d/%m/%Y}", "thành phố": cfg["city"],
                 "thời tiết": weather or "không lấy được", "việc hôm nay": todo, "sinh nhật hôm nay": birthdays}
        text = await llm_text(
            env, "Bạn là trợ lý vui tính, lễ phép của một nhóm chat Zalo, xưng 'em', gọi cả nhóm là 'các anh chị'. "
                 "Viết bản tin chào buổi sáng 6-10 dòng, nhiều năng lượng, có emoji, không dùng bảng: (1) lời chào "
                 "hợp với thứ trong tuần; (2) thời tiết: nhiệt độ thấp-cao, cảm giác, khả năng mưa, UV và lời khuyên "
                 "cụ thể (mang ô/áo mưa, kem chống nắng, áo khoác, uống đủ nước); (3) nhắc các việc hôm nay nếu có; "
                 "(4) chúc mừng sinh nhật nếu có; (5) kết bằng một câu chúc hoặc câu nói truyền cảm hứng ngắn. "
                 "Chỉ dùng số liệu được cung cấp, không bịa.",
            json.dumps(facts, ensure_ascii=False))
        if not text:
            w = weather or {}
            text = (f"☀️ Chào buổi sáng các anh chị! Hôm nay {facts['hôm nay']} ạ.\n"
                    + (f"🌡️ {cfg['city']}: {w['today']}, {w['min']}–{w['max']}°C, khả năng mưa {w['rain_chance']}%.\n"
                       if weather else "")
                    + "".join(f"📌 {x}\n" for x in todo["appointments"] + todo["reminders"])
                    + "Chúc các anh chị một ngày thật nhiều năng lượng và niềm vui nha! 💪")
        await send(env, row["chat_id"], text)


@job
async def weekly_summary(env: Env, now: datetime) -> None:
    for row in env.db.execute("SELECT chat_id FROM chat_settings WHERE weekly_on = 1").fetchall():
        cfg = chat_settings(env, row["chat_id"])
        if now.weekday() != cfg["weekly_day"] or not due_daily(env, row["chat_id"], "weekly", cfg["weekly_time"], now):
            continue
        now_ts, week = int(now.timestamp()), 7 * 86400
        chat_id = row["chat_id"]
        polls = [poll_summary(env.db, r)["text"] for r in env.db.execute(
            "SELECT * FROM polls WHERE chat_id = ? AND close_ts >= ? AND close_ts < ?",
            (chat_id, now_ts - week, now_ts + 1)).fetchall()]
        facts = {"tuần qua": agenda(env, chat_id, now_ts - week, now_ts), "bình chọn tuần qua": polls,
                 "tuần tới": agenda(env, chat_id, now_ts, now_ts + week),
                 "đố vui tuần này": leaderboard(env.db, chat_id, "week", now_ts),
                 "số lần mọi người gọi bot": [dict(r) for r in env.db.execute(
                     "SELECT sender_name, COUNT(*) n FROM messages WHERE chat_id = ? AND is_bot = 0 AND ts >= ? "
                     "GROUP BY sender_id ORDER BY n DESC LIMIT 5", (chat_id, now_ts - week))]}
        text = await llm_text(
            env, "Bạn là trợ lý vui tính, lễ phép của nhóm chat Zalo, xưng 'em', gọi 'các anh chị'. Viết bản tổng kết "
                 "tuần ngắn gọn, vui, có emoji, không dùng bảng: điểm lại tuần qua, chúc mừng người đứng đầu đố vui, "
                 "nhắc việc tuần tới. Mục nào trống thì bỏ qua. Chỉ dùng dữ liệu được cung cấp.",
            json.dumps(facts, ensure_ascii=False))
        await send(env, chat_id, text or "📊 Tổng kết tuần:\n" + json.dumps(facts, ensure_ascii=False, indent=1))


@job
async def daily_quiz(env: Env, now: datetime) -> None:
    for row in env.db.execute("SELECT chat_id, quiz_time FROM chat_settings WHERE quiz_on = 1").fetchall():
        if not due_daily(env, row["chat_id"], "quiz", row["quiz_time"], now):
            continue
        quiz = await new_quiz(env, row["chat_id"], int(now.timestamp()))
        prev = quiz.get("previous_unsolved")
        text = (f"💡 Đáp án câu đố trước: **{prev['answer']}**" + (f" ({prev['explanation']})" if prev["explanation"]
                                                                  else "") + "\n\n" if prev else "")
        if quiz.get("ok"):
            await send(env, row["chat_id"], text + f"🧠 Đố vui hôm nay: {quiz['question']}\n"
                                                   "@bot trả lời để giành điểm nha các anh chị! 🏆")
        elif text:
            await send(env, row["chat_id"], text)
