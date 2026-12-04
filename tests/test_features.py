"""Tính năng nhóm: bình chọn, điểm danh, nhắc việc, sinh nhật, quay số, đố vui, sổ tay, bản tin sáng, tổng kết tuần.

Gửi webhook vào app thật và để scheduler chạy job thật; Zalo, GLM, Open-Meteo được giả lập bằng respx.
"""
import calendar
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from test_webhook import GLM, at, event, glm_calls, glm_reply, post, sent, settings, wait_for, zalo  # noqa: F401
from zalo_agent.app import create_app
from zalo_agent.features import birthdays

VN = timezone(timedelta(hours=7))
G = dict(chat_id="g1", chat_type="GROUP")


def tool_results(mock):
    """Kết quả tool mà app gửi lại cho GLM, theo thứ tự."""
    out = []
    for body in glm_calls(mock):
        if body["messages"][-1]["role"] == "tool":
            out.append(json.loads(body["messages"][-1]["content"]))
    return out


def db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def minute_ago():
    return (datetime.now(VN) - timedelta(minutes=1)).strftime("%H:%M")


def run(mock, db_path, steps, **kw):
    """steps: [(tin nhắn, tên, sender_id, [phản hồi GLM...])]; chạy tuần tự trong nhóm g1."""
    mock.post(f"{GLM}/chat/completions").mock(side_effect=[r for *_, rs in steps for r in rs])
    with TestClient(create_app(settings(db_path=db_path, **kw))) as client:
        for i, (text, name, sender, _) in enumerate(steps):
            post(client, event(text, msg_id=f"m{i}", name=name, sender=sender, date=int(time.time() * 1000), **G))
        time.sleep(0.15)


# ---------- Bình chọn ----------
def test_poll_vote_change_and_results(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    run(zalo, p, [
        ("tạo bình chọn", "Lan", "u1", [glm_reply(tool="create_poll", args={"question": "Tối nay ăn gì?",
                                                                            "options": ["Phở", "Lẩu", "Nướng"]}),
                                          glm_reply("Đã tạo")]),
        ("chọn 2", "Lan", "u1", [glm_reply(tool="vote_poll", args={"choice": "2"}), glm_reply("ok")]),
        ("chọn lau", "Minh", "u2", [glm_reply(tool="vote_poll", args={"choice": "lau"}), glm_reply("ok")]),
        ("đổi sang phở", "Lan", "u1", [glm_reply(tool="vote_poll", args={"choice": "Phở"}), glm_reply("ok")]),
        ("chọn 9", "Hà", "u3", [glm_reply(tool="vote_poll", args={"choice": "9"}), glm_reply("ok")]),
        ("kết quả?", "Hà", "u3", [glm_reply(tool="poll_results", args={}), glm_reply("ok")]),
    ])
    created, *votes, bad, results = tool_results(zalo)
    assert created["ok"] and created["closes"] and "chọn" in created["how_to_vote"]
    assert [v["voted"] for v in votes] == ["Lẩu", "Lẩu", "Phở"]
    assert bad["ok"] is False and bad["options"] == ["Phở", "Lẩu", "Nướng"]
    assert results["total_votes"] == 2 and sorted(results["leading"]) == ["Lẩu", "Phở"]
    assert "1. Phở: 1 phiếu (Lan)" in results["text"] and "2. Lẩu: 1 phiếu (Minh)" in results["text"]


def test_poll_auto_closes_and_announces(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_poll", args={"question": "Đi đâu?", "options": ["Biển", "Núi"], "close_time": at(1)}),
        glm_reply("Tạo rồi"), glm_reply(tool="vote_poll", args={"choice": "núi"}), glm_reply("ok")])
    with TestClient(create_app(settings(db_path=p))) as client:
        post(client, event("tạo poll", msg_id="1", **G))
        post(client, event("chọn núi", msg_id="2", sender="u9", name="Phương", **G))
        db(p).execute("UPDATE polls SET close_ts = 0").connection.commit()
        assert wait_for(lambda: any("Hết giờ bình chọn" in m["text"] for m in sent(zalo)))
        time.sleep(0.2)
    [msg] = [m for m in sent(zalo) if "Hết giờ" in m["text"]]
    assert msg["chat_id"] == "g1" and "2. Núi: 1 phiếu (Phương) 🏆" in msg["text"] and "Chốt: Núi" in msg["text"]


# ---------- Điểm danh lịch hẹn ----------
def test_rsvp_shows_in_list_and_reminder(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    run(zalo, p, [
        ("hẹn", "Lan", "u1", [glm_reply(tool="create_appointment", args={"title": "Ăn lẩu", "start_time": at(2)}),
                              glm_reply("ok")]),
        ("em đi", "Minh", "u2", [glm_reply(tool="rsvp_appointment", args={"status": "going"}), glm_reply("ok")]),
        ("em bận", "Hà", "u3", [glm_reply(tool="rsvp_appointment", args={"status": "not_going"}), glm_reply("ok")]),
        ("thôi em đi", "Hà", "u3", [glm_reply(tool="rsvp_appointment", args={"status": "going"}), glm_reply("ok")]),
        ("ai đi?", "Lan", "u1", [glm_reply(tool="list_appointments", args={}), glm_reply("ok")]),
    ], reminder_interval=3600)
    *_, listing = tool_results(zalo)
    assert listing["appointments"][0]["rsvp"] == "✅ Đi (2): Minh, Hà"
    with TestClient(create_app(settings(db_path=p))):
        assert wait_for(lambda: any("Nhắc lịch hẹn" in m["text"] for m in sent(zalo)))
    reminder = next(m["text"] for m in sent(zalo) if "Nhắc lịch hẹn" in m["text"])
    assert "✅ Đi (2): Minh, Hà" in reminder


def test_rsvp_without_appointment(zalo, tmp_path):
    run(zalo, str(tmp_path / "a.db"), [
        ("em đi", "Minh", "u2", [glm_reply(tool="rsvp_appointment", args={"status": "going"}), glm_reply("ok")])])
    assert tool_results(zalo)[0]["ok"] is False


# ---------- Nhắc việc ----------
def test_one_time_reminder_fires_once(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_reminder", args={"text": "Minh nộp báo cáo", "time": at(1)}), glm_reply("ok")])
    with TestClient(create_app(settings(db_path=p))) as client:
        post(client, event("9h nhắc Minh nộp báo cáo", name="Lan", **G))
        db(p).execute("UPDATE reminders SET next_ts = 0").connection.commit()
        assert wait_for(lambda: any("Nhắc việc" in m["text"] for m in sent(zalo)))
        time.sleep(0.2)
    msgs = [m for m in sent(zalo) if "Nhắc việc" in m["text"]]
    assert len(msgs) == 1 and msgs[0]["text"] == "🔔 Nhắc việc: Minh nộp báo cáo\n👤 Lan đặt"
    assert db(p).execute("SELECT active FROM reminders").fetchone()[0] == 0


def test_recurring_reminders_reschedule(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_reminder", args={"text": t, "time": at(1), "repeat": r}) if i % 2 == 0 else glm_reply("ok")
        for t, r in [("họp", "weekly"), ("uống nước", "daily"), ("đóng quỹ", "monthly"), ("chấm công", "weekdays")]
        for i in range(2)])
    now = int(time.time())
    with TestClient(create_app(settings(db_path=p, reminder_interval=3600))) as client:
        for i, text in enumerate(["họp", "nước", "quỹ", "công"]):
            post(client, event(text, msg_id=str(i)))
    conn = db(p)
    jan31 = int(datetime(2025, 1, 31, 9, 0, tzinfo=VN).timestamp())
    for rid, next_ts, anchor in [(1, now - 3600, None), (2, now - 2 * 86400 - 3600, None), (3, jan31, 31),
                                 (4, now - 3600, None)]:
        conn.execute("UPDATE reminders SET next_ts = ?, anchor_day = COALESCE(?, anchor_day) WHERE id = ?",
                     (next_ts, anchor, rid))
    conn.commit()
    with TestClient(create_app(settings(db_path=p))):
        assert wait_for(lambda: len([m for m in sent(zalo) if "Nhắc việc" in m["text"]]) == 4)
        time.sleep(0.2)
    assert len([m for m in sent(zalo) if "Nhắc việc" in m["text"]]) == 4  # mỗi cái chỉ nhắc 1 lần
    nxt = {r["id"]: r["next_ts"] for r in conn.execute("SELECT id, next_ts FROM reminders WHERE active = 1")}
    assert nxt[1] == now - 3600 + 7 * 86400
    assert nxt[2] == now - 2 * 86400 - 3600 + 3 * 86400
    monthly = datetime.fromtimestamp(nxt[3], VN)
    assert monthly > datetime.now(VN) and (monthly.hour, monthly.minute) == (9, 0)
    assert monthly.day == min(31, calendar.monthrange(monthly.year, monthly.month)[1])
    weekday = datetime.fromtimestamp(nxt[4], VN)
    assert weekday > datetime.now(VN) and weekday.weekday() < 5


def test_reminder_list_cancel_scoped_to_chat(zalo, tmp_path):
    run(zalo, str(tmp_path / "a.db"), [
        ("nhắc", "Lan", "u1", [glm_reply(tool="create_reminder", args={"text": "A", "time": at(3)}), glm_reply("ok")]),
        ("nhắc sai", "Lan", "u1", [glm_reply(tool="create_reminder", args={"text": "B", "time": at(-1)}),
                                   glm_reply("ok")]),
        ("list", "Lan", "u1", [glm_reply(tool="list_reminders", args={}), glm_reply("ok")]),
        ("hủy", "Lan", "u1", [glm_reply(tool="cancel_reminder", args={"id": 1}), glm_reply("ok")]),
    ])
    created, past, listed, cancelled = tool_results(zalo)
    assert created["ok"] and created["repeat"] == "một lần" and past["ok"] is False
    assert [r["text"] for r in listed["reminders"]] == ["A"] and cancelled == {"ok": True, "id": 1}


# ---------- Sinh nhật ----------
def test_birthday_set_list_and_wish(zalo, tmp_path, monkeypatch):
    p = str(tmp_path / "a.db")
    today, tomorrow = datetime.now(VN), datetime.now(VN) + timedelta(days=1)
    monkeypatch.setattr(birthdays, "WISH_TIME", minute_ago())
    monkeypatch.setattr(birthdays, "EVE_TIME", minute_ago())
    zalo.post(f"{ZALO}/sendSticker").respond(json={"ok": True})
    run(zalo, p, [
        ("sn em", "Lan", "u1", [glm_reply(tool="set_birthday", args={"date": f"{today:%d/%m}/2000"}), glm_reply("ok")]),
        ("sn Minh", "Lan", "u1", [glm_reply(tool="set_birthday", args={"date": f"{tomorrow:%d/%m}", "name": "Minh"}),
                                  glm_reply("ok")]),
        ("sai", "Lan", "u1", [glm_reply(tool="set_birthday", args={"date": "31/02"}), glm_reply("ok")]),
        ("list", "Lan", "u1", [glm_reply(tool="list_birthdays", args={}), glm_reply("ok")]),
    ], reminder_interval=3600)
    me, minh, bad, listed = tool_results(zalo)
    assert me == {"ok": True, "name": "Lan", "date": f"{today:%d/%m}/2000"} and minh["name"] == "Minh"
    assert bad["ok"] is False
    assert [(b["name"], b["days_left"]) for b in listed["birthdays"]] == [("Lan", 0), ("Minh", 1)]
    zalo.post(f"{GLM}/chat/completions").respond(json={"choices": [{"message": {"content": "🎂 Chúc mừng Lan!"}}]})
    with TestClient(create_app(settings(db_path=p))):
        assert wait_for(lambda: len([m for m in sent(zalo) if "Chúc mừng Lan" in m["text"] or "mai" in m["text"]]) == 2)
        time.sleep(0.2)
    texts = [m["text"] for m in sent(zalo)]
    assert texts.count("🎂 Chúc mừng Lan!") == 1  # chỉ chúc 1 lần dù scheduler chạy nhiều lượt
    assert any(t.startswith("🎈 Psst… mai") and "Minh" in t for t in texts)
    wish_prompt = glm_calls(zalo)[-1]["messages"][1]["content"]
    assert "tròn" in wish_prompt and "tuổi" in wish_prompt


# ---------- Quay số ----------
def test_randomize_real_results(zalo, tmp_path):
    names = ["Lan", "Minh", "Hà", "Phương", "Tú"]
    run(zalo, str(tmp_path / "a.db"), [
        ("ai trả", "Lan", "u1", [glm_reply(tool="randomize", args={"action": "pick", "items": names}), glm_reply("ok")]),
        ("chia đội", "Lan", "u1", [glm_reply(tool="randomize", args={"action": "teams", "items": names, "teams": 2}),
                                   glm_reply("ok")]),
        ("xu", "Lan", "u1", [glm_reply(tool="randomize", args={"action": "coin"}), glm_reply("ok")]),
        ("xúc xắc", "Lan", "u1", [glm_reply(tool="randomize", args={"action": "dice", "count": 3}), glm_reply("ok")]),
        ("số", "Lan", "u1", [glm_reply(tool="randomize", args={"action": "number", "min": 10, "max": 20}),
                             glm_reply("ok")]),
        ("thiếu", "Lan", "u1", [glm_reply(tool="randomize", args={"action": "pick", "items": ["A"]}), glm_reply("ok")]),
    ])
    pick, teams, coin, dice, number, bad = tool_results(zalo)
    assert pick["picked"][0] in names and len(pick["picked"]) == 1
    assert sorted(sum(teams["teams"], [])) == sorted(names) and sorted(map(len, teams["teams"])) == [2, 3]
    assert coin["coin"] in ("Sấp", "Ngửa") and all(1 <= d <= 6 for d in dice["dice"]) and len(dice["dice"]) == 3
    assert 10 <= number["number"] <= 20 and bad["ok"] is False


# ---------- Đố vui ----------
QUIZ = json.dumps({"question": "Thủ đô Việt Nam?", "answers": ["Hà Nội", "Ha Noi"], "explanation": "Từ 1010"},
                  ensure_ascii=False)


def test_quiz_answer_points_and_reveal(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    run(zalo, p, [
        ("đố đi", "Lan", "u1", [glm_reply(tool="start_quiz", args={}), glm_reply(f"```json\n{QUIZ}\n```"),
                                glm_reply("Câu đố nè")]),
        ("Sài Gòn", "Minh", "u2", [glm_reply(tool="answer_quiz", args={"answer": "Sài Gòn"}), glm_reply("Sai")]),
        ("ha noi nha", "Hà", "u3", [glm_reply(tool="answer_quiz", args={"answer": "là ha noi nha"}),
                                    glm_reply("Đúng")]),
        ("ha noi", "Minh", "u2", [glm_reply(tool="answer_quiz", args={"answer": "Hà Nội"}), glm_reply("Hết")]),
        ("đố tiếp", "Lan", "u1", [glm_reply(tool="start_quiz", args={}), glm_reply(QUIZ.replace("Thủ đô", "Thủ phủ")),
                                  glm_reply("ok")]),
        ("đố nữa", "Lan", "u1", [glm_reply(tool="start_quiz", args={}), glm_reply("không phải json"), glm_reply("ok")]),
        ("bxh", "Lan", "u1", [glm_reply(tool="quiz_leaderboard", args={"period": "all"}), glm_reply("ok")]),
    ])
    started, wrong, right, closed, second, third, board = tool_results(zalo)
    assert started["ok"] and started["question"] == "Thủ đô Việt Nam?" and started["previous_unsolved"] is None
    assert wrong == {"ok": True, "correct": False, "question": "Thủ đô Việt Nam?"}
    assert right["correct"] and right["winner"] == "Hà" and right["answer"] == "Hà Nội"
    assert closed["ok"] is False  # câu đã có người giải thì đóng
    assert second["ok"] and second["previous_unsolved"] is None  # câu trước đã được giải, không công bố lại
    assert third["ok"] is False and third["previous_unsolved"]["answer"] == "Hà Nội"  # GLM trả sai định dạng
    assert board["leaderboard"] == [{"rank": 1, "name": "Hà", "points": 1}]
    assert "không trùng các câu đã ra" in glm_calls(zalo)[-4]["messages"][1]["content"]


# ---------- Sổ tay ----------
def test_notes_save_overwrite_find_delete(zalo, tmp_path):
    run(zalo, str(tmp_path / "a.db"), [
        ("ghi", "Lan", "u1", [glm_reply(tool="save_note", args={"title": "wifi nhà Lan", "content": "abc123"}),
                              glm_reply("ok")]),
        ("ghi", "Lan", "u1", [glm_reply(tool="save_note", args={"title": "STK quỹ", "content": "VCB 0123"}),
                              glm_reply("ok")]),
        ("sửa", "Lan", "u1", [glm_reply(tool="save_note", args={"title": "wifi nhà Lan", "content": "xyz789"}),
                              glm_reply("ok")]),
        ("tìm", "Minh", "u2", [glm_reply(tool="find_notes", args={"query": "wifi nha lan"}), glm_reply("ok")]),
        ("xóa", "Minh", "u2", [glm_reply(tool="delete_note", args={"id": 2}), glm_reply("ok")]),
        ("tất cả", "Minh", "u2", [glm_reply(tool="find_notes", args={}), glm_reply("ok")]),
    ])
    *_, found, deleted, everything = tool_results(zalo)
    assert [(n["title"], n["content"]) for n in found["notes"]] == [("wifi nhà Lan", "xyz789")]
    assert deleted == {"ok": True} and [n["title"] for n in everything["notes"]] == ["wifi nhà Lan"]


# ---------- Cài đặt + bản tin sáng + tổng kết tuần + đố vui hằng ngày ----------
GEO = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER = "https://api.open-meteo.com/v1/forecast"
ZALO = "https://bot-api.zaloplatforms.com/bot123:abc"
WEATHER_JSON = {"current": {"temperature_2m": 27.5, "apparent_temperature": 30.1, "relative_humidity_2m": 80,
                            "weather_code": 2},
                "daily": {"weather_code": [63], "temperature_2m_max": [31.2], "temperature_2m_min": [24.0],
                          "precipitation_probability_max": [85], "uv_index_max": [9.1]}}


def test_configure_chat_and_morning_bulletin(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    zalo.get(GEO).respond(json={"results": [{"name": "Hà Nội", "latitude": 21.02, "longitude": 105.84}]})
    weather = zalo.get(WEATHER).respond(json=WEATHER_JSON)
    run(zalo, p, [
        ("bật bản tin", "Lan", "u1", [glm_reply(tool="configure_chat", args={
            "morning_bulletin": True, "morning_time": minute_ago(), "city": "Hà Nội"}), glm_reply("ok")]),
        ("giờ sai", "Lan", "u1", [glm_reply(tool="configure_chat", args={"quiz_time": "25:00"}), glm_reply("ok")]),
        ("hẹn", "Lan", "u1", [glm_reply(tool="create_appointment", args={"title": "Ăn trưa",
                                                                          "start_time": at(0.5)}), glm_reply("ok")]),
    ], reminder_interval=3600)
    configured, bad, _ = tool_results(zalo)
    assert configured["morning_bulletin"].startswith("BẬT") and "(Hà Nội)" in configured["morning_bulletin"]
    assert configured["weekly_summary"].startswith("tắt") and bad["ok"] is False
    zalo.post(f"{GLM}/chat/completions").respond(json={"choices": [{"message": {"content": "☀️ Chào buổi sáng!"}}]})
    with TestClient(create_app(settings(db_path=p))):
        assert wait_for(lambda: any(m["text"] == "☀️ Chào buổi sáng!" for m in sent(zalo)))
        time.sleep(0.3)
    assert [m["text"] for m in sent(zalo)].count("☀️ Chào buổi sáng!") == 1
    assert weather.calls.last.request.url.params["latitude"] == "21.02"
    facts = json.loads(glm_calls(zalo)[-1]["messages"][1]["content"])
    assert facts["thành phố"] == "Hà Nội" and facts["thời tiết"]["rain_chance"] == 85
    assert facts["thời tiết"]["today"].startswith("mưa vừa") and "Ăn trưa" in facts["việc hôm nay"]["appointments"][0]
    assert "ô/áo mưa" in glm_calls(zalo)[-1]["messages"][0]["content"]


def test_morning_bulletin_fallback_when_glm_down(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    zalo.get(WEATHER).respond(json=WEATHER_JSON)
    run(zalo, p, [("bật", "Lan", "u1", [glm_reply(tool="configure_chat", args={
        "morning_bulletin": True, "morning_time": minute_ago()}), glm_reply("ok")])], reminder_interval=3600)
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=httpx.ConnectTimeout("t"))
    with TestClient(create_app(settings(db_path=p))):
        assert wait_for(lambda: any("Chào buổi sáng" in m["text"] for m in sent(zalo)))
    text = next(m["text"] for m in sent(zalo) if "Chào buổi sáng" in m["text"])
    assert "TP. Hồ Chí Minh: mưa vừa" in text and "24.0–31.2°C" in text and "85%" in text


def test_get_weather_tool(zalo, tmp_path):
    zalo.get(GEO).respond(json={"results": []})
    zalo.get(WEATHER).respond(json=WEATHER_JSON)
    run(zalo, str(tmp_path / "a.db"), [
        ("thời tiết", "Lan", "u1", [glm_reply(tool="get_weather", args={}), glm_reply("ok")]),
        ("ở Atlantis", "Lan", "u1", [glm_reply(tool="get_weather", args={"city": "Atlantis"}), glm_reply("ok")])])
    here, nowhere = tool_results(zalo)
    assert here["place"] == "TP. Hồ Chí Minh" and here["max"] == 31.2 and nowhere["ok"] is False


PHU_NHUAN = {"results": [
    {"name": "Phú Nhuận", "admin1": "Đà Nẵng", "country_code": "VN", "latitude": 15.8, "longitude": 108.117},
    {"name": "Phú Nhuận", "admin1": "Thành phố Hồ Chí Minh", "country_code": "VN", "latitude": 10.8, "longitude": 106.68}]}


def test_weather_district_with_province_estimate_and_date(zalo, tmp_path):
    zalo.get(GEO).mock(side_effect=lambda req: httpx.Response(200, json=PHU_NHUAN if "Ph" in req.url.params["name"]
                                                                   else {"results": []}))
    weather = zalo.get(WEATHER).respond(json=WEATHER_JSON)
    tomorrow = (datetime.now(VN) + timedelta(days=1)).strftime("%Y-%m-%d")
    run(zalo, str(tmp_path / "a.db"), [
        ("Phú Nhuận", "Lan", "u1", [glm_reply(tool="get_weather", args={"place": "Phú Nhuận", "province": "Hồ Chí Minh"}),
                                    glm_reply("ok")]),
        ("Q7", "Lan", "u1", [glm_reply(tool="get_weather", args={"place": "Quận 7", "province": "Hồ Chí Minh"}),
                             glm_reply("ok")]),
        ("Q7 lại", "Lan", "u1", [glm_reply(tool="get_weather", args={"place": "Quận 7", "lat": 10.73, "lon": 106.72,
                                                                     "date": tomorrow}), glm_reply("ok")]),
        ("10 ngày", "Lan", "u1", [glm_reply(tool="get_weather", args={"date": "2099-01-01"}), glm_reply("ok")]),
    ])
    pn, q7_miss, q7, far = tool_results(zalo)
    assert pn["place"] == "Phú Nhuận, Thành phố Hồ Chí Minh" and "now_temp" in pn and pn["today"].startswith("mưa")
    assert q7_miss["ok"] is False and "lat/lon" in q7_miss["error"]
    assert q7["place"] == "Quận 7" and q7["note"] == "toạ độ ước lượng" and "now_temp" not in q7 and "forecast" in q7
    assert far["ok"] is False
    params = [c.request.url.params for c in weather.calls]
    assert params[0]["latitude"] == "10.8" and params[0]["forecast_days"] == "1"
    assert params[1]["latitude"] == "10.73" and params[1]["start_date"] == params[1]["end_date"] == tomorrow


def test_weekly_summary_and_daily_quiz_jobs(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    run(zalo, p, [("bật", "Lan", "u1", [glm_reply(tool="configure_chat", args={
        "weekly_summary": True, "weekly_day": datetime.now(VN).weekday(), "weekly_time": minute_ago(),
        "daily_quiz": True, "quiz_time": minute_ago()}), glm_reply("ok")])], reminder_interval=3600)
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=lambda req: httpx.Response(200, json={"choices": [{
        "message": {"content": QUIZ if "câu đố" in req.content.decode() else "📊 Tuần này vui ghê!"}}]}))
    with TestClient(create_app(settings(db_path=p))):
        assert wait_for(lambda: {"📊 Tuần này vui ghê!", "🧠"} <= {m["text"][:20].split(" ")[0] if m["text"].startswith(
            "🧠") else m["text"] for m in sent(zalo)})
        time.sleep(0.3)
    texts = [m["text"] for m in sent(zalo)]
    assert texts.count("📊 Tuần này vui ghê!") == 1
    assert [t for t in texts if t.startswith("🧠")] == [
        "🧠 Đố vui hôm nay: Thủ đô Việt Nam?\n@bot trả lời để giành điểm nha các anh chị! 🏆"]


def test_tool_crash_returns_error_not_silence(zalo, tmp_path, monkeypatch):
    from zalo_agent import core

    async def boom(ctx, args):
        raise RuntimeError("x")
    monkeypatch.setitem(core.HANDLERS, "find_notes", boom)
    run(zalo, str(tmp_path / "a.db"), [("tìm", "Lan", "u1", [glm_reply(tool="find_notes", args={}),
                                                             glm_reply("Dạ em lỗi rồi ạ")])])
    assert tool_results(zalo)[0]["ok"] is False and sent(zalo)[-1]["text"] == "Dạ em lỗi rồi ạ"


# ---------- Tin nhóm từ tài khoản phụ (service listener, zca-js) ----------
INGEST_SECRET = "ingest-secret-1234567890"


def ingest(client, text, sender="9001", name="Băng Phương", thread="777", ts=None, secret=INGEST_SECRET):
    return client.post("/internal/ingest", headers={"X-Ingest-Secret": secret}, json={
        "thread_id": thread, "sender_id": sender, "sender_name": name, "text": text,
        "ts": ts if ts is not None else int(time.time() * 1000)})


def chat_rows(path):
    return [(r["chat_id"], r["sender_name"], r["text"]) for r in db(path).execute(
        "SELECT * FROM messages WHERE is_bot = 0 ORDER BY ts, id")]


def test_ingest_requires_secret(zalo, tmp_path):
    with TestClient(create_app(settings(db_path=str(tmp_path / "a.db"), ingest_secret=INGEST_SECRET))) as client:
        assert ingest(client, "hi", secret="sai").status_code == 403
        assert client.post("/internal/ingest", json={"thread_id": "1", "text": "x"}).status_code == 403
    with TestClient(create_app(settings(db_path=str(tmp_path / "b.db")))) as client:  # chưa cấu hình = tắt
        assert ingest(client, "hi", secret="").status_code == 403


def test_group_auto_link_webhook_first_then_full_history(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    zalo.post(f"{ZALO}/getMe").respond(json={"ok": True, "result": {"display_name": "Bot Bwiuta Agent"}})
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply("Dạ em đây"), glm_reply(tool="get_messages", args={"start_time": at(-1)}), glm_reply("Tóm tắt")])
    now_ms = int(time.time() * 1000) - 30_000  # mọi tin nằm trong quá khứ để get_messages (tới "bây giờ") thấy
    with TestClient(create_app(settings(db_path=p, ingest_secret=INGEST_SECRET))) as client:
        assert ingest(client, "trước khi ghép nè", ts=now_ms - 60_000).json()["skipped"] == "unlinked"  # không lưu
        post(client, event("@Bot Bwiuta Agent alo", msg_id="1", name="Tuấn Anh", sender="u1", date=now_ms, **G))
        ingest(client, "@Bot Bwiuta Agent alo", sender="9000", name="Tuấn Anh", ts=now_ms + 800)  # cùng tin -> ghép
        ingest(client, "Băng Phương iuuu Tuấn Anhh", ts=now_ms + 5000)    # tin không @bot, giờ vào đúng nhóm
        assert ingest(client, "Dạ em đây", name="Bot Bwiuta Agent").json()["skipped"] == "bot"
        post(client, event("@Bot Bwiuta Agent tóm tắt 1 tiếng qua", msg_id="2", name="Tuấn Anh", sender="u1",
                           date=now_ms + 9000, **G))
        time.sleep(0.2)
    assert db(p).execute("SELECT zca_thread_id, chat_id FROM group_links").fetchall()[0][:] == ("777", "g1")
    assert chat_rows(p) == [
        ("g1", "Tuấn Anh", "@Bot Bwiuta Agent alo"),            # chỉ còn 1 bản (của webhook)
        ("g1", "Băng Phương", "Băng Phương iuuu Tuấn Anhh"),
        ("g1", "Tuấn Anh", "@Bot Bwiuta Agent tóm tắt 1 tiếng qua")]
    summary = json.loads(glm_calls(zalo)[-1]["messages"][-1]["content"])
    assert "Băng Phương: Băng Phương iuuu Tuấn Anhh" in summary["messages"]
    system = glm_calls(zalo)[-1]["messages"][0]["content"]
    assert "đã bật ghi tin đầy đủ" in system and "chỉ chuyển cho em những tin nhắn có @nhắc" not in system


def test_group_auto_link_listener_first_and_dedupe_after_link(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    zalo.post(f"{ZALO}/getMe").respond(json={"ok": True, "result": {"display_name": "Bot Bwiuta Agent"}})
    now_ms = int(time.time() * 1000)
    with TestClient(create_app(settings(db_path=p, ingest_secret=INGEST_SECRET))) as client:
        ingest(client, "@Bot Bwiuta Agent chào", name="Tuấn Anh", ts=now_ms)   # tài khoản phụ thấy trước
        post(client, event("@Bot Bwiuta Agent chào", msg_id="1", name="Tuấn Anh", sender="u1", date=now_ms + 1500, **G))
        # Sau khi ghép: tin @bot tới tài khoản phụ trước hoặc sau webhook đều chỉ lưu 1 bản
        ingest(client, "@Bot Bwiuta Agent lần 2", name="Tuấn Anh", ts=now_ms + 20_000)
        post(client, event("@Bot Bwiuta Agent lần 2", msg_id="2", name="Tuấn Anh", sender="u1", date=now_ms + 20_500, **G))
        post(client, event("@Bot Bwiuta Agent lần 3", msg_id="3", name="Tuấn Anh", sender="u1", date=now_ms + 30_000, **G))
        assert ingest(client, "@Bot Bwiuta Agent lần 3", name="Tuấn Anh", ts=now_ms + 30_400).json()["duplicate"]
        time.sleep(0.2)
    rows = chat_rows(p)
    assert [r[2] for r in rows] == ["@Bot Bwiuta Agent chào", "@Bot Bwiuta Agent lần 2", "@Bot Bwiuta Agent lần 3"]
    assert {r[0] for r in rows} == {"g1"}
    assert all(sid == "u1" for (sid,) in db(p).execute("SELECT sender_id FROM messages WHERE is_bot = 0"))


def test_other_groups_of_alt_account_not_stored(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    zalo.post(f"{ZALO}/getMe").respond(json={"ok": True, "result": {"display_name": "Bot Bwiuta Agent"}})
    with TestClient(create_app(settings(db_path=p, ingest_secret=INGEST_SECRET))) as client:
        assert ingest(client, "tin công việc nhóm khác", thread="555").json()["skipped"] == "unlinked"
        # tin nhắc tên bot ở nhóm chưa ghép: giữ tạm để chờ ghép, quá 10 phút thì tự xóa
        ingest(client, "@Bot Bwiuta Agent không khớp nhóm nào", thread="555", ts=int(time.time() * 1000))
        ingest(client, "@Bot Bwiuta Agent cũ", thread="556", ts=int((time.time() - 700) * 1000))
        post(client, event("@Bot xin chào", msg_id="1", **G))
        assert wait_for(lambda: [r[2] for r in chat_rows(p) if r[0].startswith("zca:")]
                        == ["@Bot Bwiuta Agent không khớp nhóm nào"])
    assert db(p).execute("SELECT COUNT(*) FROM group_links").fetchone()[0] == 0


def test_weather_card_sent_before_glm_comment(zalo, tmp_path):
    zalo.get(WEATHER).respond(json=WEATHER_JSON)
    run(zalo, str(tmp_path / "a.db"), [("thời tiết", "Lan", "u1", [
        glm_reply(tool="get_weather", args={}), glm_reply("Nhớ mang ô nha các anh chị ☂️")])])
    card, comment = [m for m in sent(zalo) if m["chat_id"] == "g1"]
    assert card["parse_mode"] == "markdown" and card["text"].startswith("# 📍 TP. Hồ Chí Minh\nHôm nay ")
    assert "{big}có mây ⛅ · 28°C{/big}" in card["text"]                     # 27.5 -> làm tròn
    assert "☔ Khả năng mưa: **{red}85%{/red}**" in card["text"]               # >= 70% đỏ
    assert "{orange}9 (rất cao){/orange}" not in card["text"] and "{red}9 (rất cao){/red}" in card["text"]
    assert "**24°C → {green}31°C{/green}**" in card["text"]
    assert comment["text"] == "Nhớ mang ô nha các anh chị ☂️"
    assert "KHÔNG lặp lại" in tool_results(zalo)[0]["reply_rule"]


# ---------- Chức năng gốc của Zalo qua tài khoản phụ (listener /action) ----------
ACTION_URL = "http://listener:8791/action"


def linked(path):
    """Ghép sẵn nhóm g1 với thread 777 của tài khoản phụ."""
    conn = db(path)
    conn.execute("CREATE TABLE IF NOT EXISTS group_links (zca_thread_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, "
                 "linked_ts INTEGER NOT NULL)")
    conn.execute("INSERT INTO group_links VALUES ('777', 'g1', 0)")
    conn.commit()


def actions(route):
    return [(json.loads(c.request.content), c.request.headers.get("x-ingest-secret")) for c in route.calls]


def test_native_poll_reminder_note_announcement(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    linked(p)
    action = zalo.post(ACTION_URL).respond(json={"ok": True, "poll_id": 42})
    close = at(5)
    run(zalo, p, [
        ("poll", "Lan", "u1", [glm_reply(tool="create_poll", args={"question": "Ăn gì?", "options": ["Phở", "Lẩu"],
                                                                     "close_time": close, "allow_multi": True}),
                               glm_reply("ok")]),
        ("nhắc", "Lan", "u1", [glm_reply(tool="create_reminder", args={"text": "Họp", "time": at(2), "repeat": "weekly"}),
                               glm_reply("ok")]),
        ("thứ 2-6", "Lan", "u1", [glm_reply(tool="create_reminder", args={"text": "Chấm công", "time": at(2),
                                                                           "repeat": "weekdays"}), glm_reply("ok")]),
        ("ghi chú", "Lan", "u1", [glm_reply(tool="create_group_note", args={"text": "Quỹ: VCB 0123"}), glm_reply("ok")]),
        ("thông báo", "Lan", "u1", [glm_reply(tool="send_announcement", args={"text": "Mai nghỉ", "level": "urgent"}),
                                    glm_reply("ok")]),
    ], ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL, reminder_interval=3600)
    poll, weekly, weekdays, note, announce = tool_results(zalo)
    assert poll["native"] and weekly["native"] and "native" not in weekdays and note["pinned"] and announce["ok"]
    calls = actions(action)
    assert all(secret == INGEST_SECRET and body["thread_id"] == "777" for body, secret in calls)
    bodies = [body for body, _ in calls if body["action"] != "members"]  # members: bot tra vai trò người nhắn
    assert bodies[0] == {"action": "poll", "question": "Ăn gì?", "options": ["Phở", "Lẩu"], "allow_multi": True,
                         "anonymous": False, "expired_ms": parse_ts_ms(close), "thread_id": "777"}
    assert bodies[1]["action"] == "reminder" and bodies[1]["repeat"] == 2 and bodies[1]["title"] == "Họp"
    assert [b["action"] for b in bodies] == ["poll", "reminder", "note", "message"]   # thứ 2-6: không có bản gốc
    assert bodies[3] == {"action": "message", "text": "Mai nghỉ", "urgency": 2, "mention_all": True, "thread_id": "777"}
    conn = db(p)
    assert conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0] == 0          # bình chọn gốc, không lưu bản bot
    assert [r[0] for r in conn.execute("SELECT text FROM reminders")] == ["Chấm công"]


def parse_ts_ms(text):
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=VN).timestamp()) * 1000


def test_native_falls_back_when_listener_fails_or_group_not_linked(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    linked(p)
    zalo.post(ACTION_URL).respond(status_code=502, json={"ok": False, "error": "x"})
    run(zalo, p, [
        ("poll", "Lan", "u1", [glm_reply(tool="create_poll", args={"question": "Ăn gì?", "options": ["Phở", "Lẩu"]}),
                               glm_reply("ok")]),
        ("note", "Lan", "u1", [glm_reply(tool="create_group_note", args={"text": "x"}), glm_reply("ok")]),
    ], ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL)
    poll, note = tool_results(zalo)
    assert poll["ok"] and "native" not in poll and poll["how_to_vote"]       # bình chọn của bot như cũ
    assert note["ok"] is False and "save_note" in note["error"]


def test_appointment_reminder_uses_mention_all_then_falls_back(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    linked(p)
    action = zalo.post(ACTION_URL).respond(json={"ok": True})
    run(zalo, p, [("hẹn", "Lan", "u1", [glm_reply(tool="create_appointment", args={"title": "Ăn lẩu", "start_time": at(2)}),
                                        glm_reply("ok")])],
        ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL, reminder_interval=3600)
    with TestClient(create_app(settings(db_path=p, ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL))):
        assert wait_for(lambda: any(b.get("text", "").startswith("⏰ Nhắc lịch hẹn: Ăn lẩu") for b, _ in actions(action)))
    body = next(b for b, _ in actions(action) if b.get("text", "").startswith("⏰"))
    assert body["mention_all"] is True and body["urgency"] == 1
    assert not any("Nhắc lịch hẹn" in m["text"] for m in sent(zalo))   # không gửi trùng bằng bot
    # Listener lỗi -> bot gửi như cũ
    p2 = str(tmp_path / "b.db")
    linked(p2)
    action.respond(status_code=502, json={"ok": False})
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_appointment", args={"title": "Đi bida", "start_time": at(2)}), glm_reply("ok")])
    with TestClient(create_app(settings(db_path=p2, ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL))) as c:
        post(c, event("hẹn", msg_id="x", **G))
        assert wait_for(lambda: any("Nhắc lịch hẹn: Đi bida" in m["text"] for m in sent(zalo)))


# ---------- Thành viên: xem / kick (2 bước, chỉ trưởng-phó nhóm) / thêm lại ----------
MEMBERS = {"ok": True, "name": "Nhóm test", "creator_id": "z-owner", "admin_ids": ["z-admin"], "me": "z-alt",
           "total": 5, "members": [{"id": "z-owner", "name": "Phạm Tuấn Anh"}, {"id": "z-admin", "name": "Đức Minh"},
                                   {"id": "z-bp", "name": "Băng Phương"}, {"id": "z-pa", "name": "Phương Anh"},
                                   {"id": "z-mh", "name": "Minh Hoàng"}, {"id": "z-alt", "name": "Tài khoản phụ"},
                                   {"id": "z-bot", "name": "Bot Bwiuta Agent"}]}


def listener(zalo, kicked=()):
    state = {"kicked": set(kicked)}

    def handle(req):
        body = json.loads(req.content)
        if body["action"] == "members":
            return httpx.Response(200, json={**MEMBERS, "members": [m for m in MEMBERS["members"]
                                                                     if m["id"] not in state["kicked"]]})
        if body["action"] == "kick":
            state["kicked"].add(body["member_id"])
        if body["action"] == "add":
            state["kicked"].discard(body["member_id"])
        return httpx.Response(200, json={"ok": True, "failed": []})
    return zalo.post(ACTION_URL).mock(side_effect=handle)


def person(path, bot_id, zca_uid):
    conn = db(path)
    conn.execute("CREATE TABLE IF NOT EXISTS person_links (bot_sender_id TEXT PRIMARY KEY, zca_uid TEXT NOT NULL, "
                 "linked_ts INTEGER)")
    conn.execute("INSERT OR REPLACE INTO person_links VALUES (?, ?, 0)", (bot_id, zca_uid))
    conn.commit()


def kick_calls(route):
    return [b for b, _ in actions(route) if b["action"] in ("kick", "add")]


def test_person_ids_linked_from_same_bot_message(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    linked(p)
    zalo.post(f"{ZALO}/getMe").respond(json={"ok": True, "result": {"display_name": "Bot Bwiuta Agent"}})
    now_ms = int(time.time() * 1000) - 10_000
    with TestClient(create_app(settings(db_path=p, ingest_secret=INGEST_SECRET))) as client:
        post(client, event("@Bot Bwiuta Agent alo", msg_id="1", sender="bot-ta", name="Tuấn Anh", date=now_ms, **G))
        ingest(client, "@Bot Bwiuta Agent alo", sender="z-owner", name="Tuấn Anh", ts=now_ms + 500)   # webhook trước
        ingest(client, "@Bot Bwiuta Agent hi", sender="z-bp", name="Băng Phương", ts=now_ms + 1000)   # zca trước
        post(client, event("@Bot Bwiuta Agent hi", msg_id="2", sender="bot-bp", name="Băng Phương", date=now_ms + 1500, **G))
        time.sleep(0.1)
    assert dict(db(p).execute("SELECT bot_sender_id, zca_uid FROM person_links").fetchall()) == {
        "bot-ta": "z-owner", "bot-bp": "z-bp"}


def test_list_members_for_everyone(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    linked(p)
    listener(zalo)
    run(zalo, p, [("ai trong nhóm", "Băng Phương", "bot-bp", [glm_reply(tool="list_members", args={}), glm_reply("ok")])],
        ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL)
    [res] = tool_results(zalo)
    assert res["total"] == 5 and {"name": "Phạm Tuấn Anh", "role": "trưởng nhóm"} in res["members"]
    assert {"name": "Đức Minh", "role": "phó nhóm"} in res["members"] and {"name": "Băng Phương"} in res["members"]


def test_kick_requires_admin_and_confirmation_in_later_message(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    linked(p)
    person(p, "bot-ta", "z-owner")
    person(p, "bot-bp", "z-bp")
    route = listener(zalo)
    zalo.post(f"{ZALO}/getMe").respond(json={"ok": True, "result": {"display_name": "Bot Bwiuta Agent"}})
    run(zalo, p, [
        ("kick bot", "Phạm Tuấn Anh", "bot-ta", [glm_reply(tool="kick_member", args={"member": "Bot Bwiuta Agent"}),
                                                glm_reply("Không được")]),
        # thành viên thường không kick được
        ("kick Minh Hoàng", "Băng Phương", "bot-bp", [glm_reply(tool="kick_member", args={"member": "Minh Hoàng"}),
                                                      glm_reply("Không được")]),
        # trưởng nhóm: GLM cố xác nhận luôn trong cùng lượt -> bị chặn
        ("kick Minh Hoàng", "Phạm Tuấn Anh", "bot-ta", [
            glm_reply(tool="kick_member", args={"member": "minh hoang"}),
            glm_reply(tool="kick_member", args={"member": "minh hoang", "confirm": True}), glm_reply("Chắc chưa?")]),
        ("ừ kick đi", "Phạm Tuấn Anh", "bot-ta", [glm_reply(tool="kick_member", args={"member": "Minh Hoàng",
                                                                                     "confirm": True}), glm_reply("Xong")]),
        ("kick Đức Minh", "Phạm Tuấn Anh", "bot-ta", [glm_reply(tool="kick_member", args={"member": "Đức Minh"}),
                                                     glm_reply("Không được")]),
        ("kick Phương", "Phạm Tuấn Anh", "bot-ta", [glm_reply(tool="kick_member", args={"member": "Phương"}),
                                                   glm_reply("Ai?")]),
    ], ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL)
    bot, denied, proposed, same_turn, done, admin, ambiguous = tool_results(zalo)
    assert bot["ok"] is False and "chính bot" in bot["error"]
    assert denied["ok"] is False and "trưởng nhóm hoặc phó nhóm" in denied["error"]
    assert proposed["needs_confirmation"] and proposed["member"] == "Minh Hoàng"
    assert same_turn["ok"] is False                       # không tự xác nhận trong cùng lượt
    assert done == {"ok": True, "kicked": "Minh Hoàng"}
    assert admin["ok"] is False and ambiguous["candidates"] == ["Băng Phương", "Phương Anh"]
    assert kick_calls(route) == [{"action": "kick", "member_id": "z-mh", "thread_id": "777"}]
    assert db(p).execute("SELECT member_name, action, by_name FROM member_actions").fetchall()[0][:] == (
        "Minh Hoàng", "kick", "Phạm Tuấn Anh")


def test_add_back_kicked_member(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    linked(p)
    person(p, "bot-ta", "z-owner")
    conn = db(p)
    conn.execute("CREATE TABLE IF NOT EXISTS member_actions (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, "
                 "member_id TEXT NOT NULL, member_name TEXT, action TEXT NOT NULL, by_name TEXT, ts INTEGER NOT NULL)")
    conn.execute("INSERT INTO member_actions (chat_id, member_id, member_name, action, by_name, ts) "
                 "VALUES ('g1', 'z-mh', 'Minh Hoàng', 'kick', 'Phạm Tuấn Anh', 0)")
    conn.commit()
    route = listener(zalo, kicked={"z-mh"})
    run(zalo, p, [
        ("add lại Minh Hoàng", "Phạm Tuấn Anh", "bot-ta", [glm_reply(tool="add_member", args={"member": "minh hoang"}),
                                                          glm_reply("Đã thêm")]),
        ("add lại lần nữa", "Phạm Tuấn Anh", "bot-ta", [glm_reply(tool="add_member", args={}), glm_reply("Đã ở trong")]),
        ("add người lạ", "Phạm Tuấn Anh", "bot-ta", [glm_reply(tool="add_member", args={"member": "Ai đó"}),
                                                     glm_reply("Không có")]),
    ], ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL)
    added, already, unknown = tool_results(zalo)
    assert added["added"] == "Minh Hoàng" and "đang ở trong nhóm" in already["error"] and unknown["ok"] is False
    assert kick_calls(route) == [{"action": "add", "member_id": "z-mh", "thread_id": "777"}]



# ---------- Lệnh của trưởng/phó nhóm được ưu tiên + quy định nhóm ----------
def test_admin_priority_prompt_and_group_rules(zalo, tmp_path):
    p = str(tmp_path / "a.db")
    linked(p)
    person(p, "bot-ta", "z-owner")
    person(p, "bot-bp", "z-bp")
    listener(zalo)
    run(zalo, p, [
        ("từ giờ không gửi sticker", "Phạm Tuấn Anh", "bot-ta", [
            glm_reply(tool="add_group_rule", args={"text": "Không gửi sticker"}), glm_reply("Dạ")]),
        ("bỏ quy định đi", "Băng Phương", "bot-bp", [glm_reply(tool="delete_group_rule", args={"id": 1}),
                                                     glm_reply("Không được ạ")]),
        ("chào", "Băng Phương", "bot-bp", [glm_reply("Dạ chào")]),
        ("chào", "Phạm Tuấn Anh", "bot-ta", [glm_reply("Dạ chào")]),
    ], ingest_secret=INGEST_SECRET, listener_action_url=ACTION_URL)
    added, denied = tool_results(zalo)
    assert added["ok"] and denied["ok"] is False and "trưởng nhóm hoặc phó nhóm" in denied["error"]
    member_sys, owner_sys = [c["messages"][0]["content"] for c in glm_calls(zalo)[-2:]]
    for system in (member_sys, owner_sys):
        assert "QUY ĐỊNH của trưởng/phó nhóm" in system and "- Không gửi sticker (Phạm Tuấn Anh)" in system
    assert "TRƯỞNG NHÓM của nhóm" in owner_sys and "ưu tiên tuyệt đối" in owner_sys
    assert "thành viên thường" in member_sys and "ưu tiên tuyệt đối" not in member_sys
