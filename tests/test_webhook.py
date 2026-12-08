"""Kiểm tra /webhook qua app thật, giả lập Zalo Bot API và GLM bằng respx."""
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from zalo_agent.app import LLM_ERROR_TEXT, STICKERS, create_app
from zalo_agent.zalo import ZALO_API, Settings

TOKEN = "123:abc"
SECRET = "secret-token-123"
GLM = "https://glm.test/v1"


def settings(**kw) -> Settings:
    base = dict(zalo_token=TOKEN, webhook_secret=SECRET, base_url=GLM, api_key="k", model="deepseek/deepseek-v4.1-flash",
                timeout=5, group_triggers=[], history_messages=20, system_prompt="", host="", port=0,
                db_path=":memory:", reminder_hours=3, reminder_interval=0.05, retention_days=30)
    return Settings(**{**base, **kw})


def event(text, chat_id="user1", chat_type="PRIVATE", msg_id="m1", name="Ted", event_name="message.text.received",
          date=1, sender="user1"):
    return {"event_name": event_name, "message": {
        "message_id": msg_id, "date": date, "message_type": "CHAT_TEXT",
        "from": {"id": sender, "display_name": name, "is_bot": False},
        "chat": {"id": chat_id, "chat_type": chat_type}, "text": text}}


@pytest.fixture
def zalo():
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ZALO_API}/bot{TOKEN}/sendChatAction").respond(json={"ok": True})
        mock.post(f"{ZALO_API}/bot{TOKEN}/sendSticker").respond(json={"ok": True, "result": {"message_id": "s"}})
        mock.post(f"{ZALO_API}/bot{TOKEN}/sendMessage").respond(json={"ok": True, "result": {"message_id": "x"}})
        mock.post(f"{GLM}/chat/completions").respond(
            json={"choices": [{"message": {"role": "assistant", "content": "Chào bạn!"}}]})
        yield mock


def sent(mock):
    return [json.loads(c.request.content) for c in mock.calls if c.request.url.path.endswith("/sendMessage")]


def glm_calls(mock):
    return [json.loads(c.request.content) for c in mock.calls if c.request.url.path.endswith("/chat/completions")]


def post(client, body, secret=SECRET):
    return client.post("/webhook", json=body, headers={"X-Bot-Api-Secret-Token": secret})


def test_rejects_wrong_secret(zalo):
    with TestClient(create_app(settings())) as client:
        assert post(client, event("hi"), secret="wrong").status_code == 403
        assert client.post("/webhook", json=event("hi")).status_code == 403
    assert not zalo.calls


def test_empty_secret_config_rejects_everything(zalo):
    with TestClient(create_app(settings(webhook_secret=""))) as client:
        assert post(client, event("hi"), secret="").status_code == 403


def test_test_webhook_body_gets_2xx(zalo):
    with TestClient(create_app(settings())) as client:
        assert post(client, {"event_name": "ping"}).status_code == 200
        assert client.post("/webhook", content=b"not json",
                           headers={"X-Bot-Api-Secret-Token": SECRET}).status_code == 200
    assert not zalo.calls


def test_private_message_gets_glm_reply(zalo):
    with TestClient(create_app(settings())) as client:
        assert post(client, event("Xin chào")).json() == {"message": "Success"}
    body = glm_calls(zalo)[0]
    assert body["model"] == "deepseek/deepseek-v4.1-flash"
    assert body["messages"][-1] == {"role": "user", "content": "Xin chào"}
    assert sent(zalo) == [{"chat_id": "user1", "text": "Chào bạn!", "parse_mode": "markdown"}]


def test_history_kept_per_chat(zalo):
    with TestClient(create_app(settings())) as client:
        post(client, event("Câu 1", msg_id="m1"))
        post(client, event("Câu 2", msg_id="m2"))
    second = glm_calls(zalo)[1]["messages"][1:]
    assert [m["content"] for m in second] == ["Câu 1", "Chào bạn!", "Câu 2"]


def test_duplicate_message_id_processed_once(zalo):
    with TestClient(create_app(settings())) as client:
        post(client, event("Xin chào", msg_id="dup"))
        post(client, event("Xin chào", msg_id="dup"))
    assert len(glm_calls(zalo)) == 1


def test_group_replies_to_group_id_with_sender_names(zalo):
    with TestClient(create_app(settings())) as client:
        post(client, event("Bot ơi mấy giờ rồi", chat_id="group9", chat_type="GROUP", name="Lan"))
    body = glm_calls(zalo)[0]
    assert body["messages"][-1]["content"] == "Lan: Bot ơi mấy giờ rồi"
    assert "nhóm chat" in body["messages"][0]["content"]
    assert sent(zalo)[0]["chat_id"] == "group9"


def test_group_triggers_only_reply_when_called_but_keep_context(zalo):
    with TestClient(create_app(settings(group_triggers=["bot ơi"]))) as client:
        post(client, event("hôm nay ăn gì", chat_id="g", chat_type="GROUP", msg_id="a", name="Lan"))
        assert not glm_calls(zalo)
        post(client, event("Bot ơi gợi ý đi", chat_id="g", chat_type="GROUP", msg_id="b", name="Minh"))
    contents = [m["content"] for m in glm_calls(zalo)[0]["messages"][1:]]
    assert contents == ["Lan: hôm nay ăn gì", "Minh: Bot ơi gợi ý đi"]
    assert len(sent(zalo)) == 1


def test_ignores_bot_senders(zalo):
    body = event("hi")
    body["message"]["from"]["is_bot"] = True
    with TestClient(create_app(settings())) as client:
        post(client, body)
    assert not zalo.calls


def test_image_in_private_gets_notice_but_not_in_group(zalo):
    with TestClient(create_app(settings())) as client:
        post(client, event("", msg_id="i1", event_name="message.image.received"))
        post(client, event("", chat_type="GROUP", chat_id="g", msg_id="i2", event_name="message.image.received"))
    assert [m["chat_id"] for m in sent(zalo)] == ["user1"]
    assert not glm_calls(zalo)


def test_reset_clears_history(zalo):
    with TestClient(create_app(settings())) as client:
        post(client, event("Câu 1", msg_id="m1"))
        post(client, event("/reset", msg_id="m2"))
        post(client, event("Câu 2", msg_id="m3"))
    assert [m["content"] for m in glm_calls(zalo)[1]["messages"][1:]] == ["Câu 2"]


def test_glm_failure_sends_fallback(zalo):
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=httpx.ConnectTimeout("t"))
    with TestClient(create_app(settings())) as client:
        post(client, event("hi"))
    assert sent(zalo)[0]["text"] == LLM_ERROR_TEXT


def test_long_answer_split_under_zalo_limit(zalo):
    long = "\n".join(f"Dòng {i} " + "x" * 300 for i in range(20)) + "\n" + "y" * 4500
    zalo.post(f"{GLM}/chat/completions").respond(json={"choices": [{"message": {"content": long}}]})
    with TestClient(create_app(settings())) as client:
        post(client, event("hi"))
    chunks = [m["text"] for m in sent(zalo)]
    assert len(chunks) > 1 and all(0 < len(c) <= 2000 for c in chunks)
    assert "".join(chunks).replace("\n", "") == long.replace("\n", "")


# ---------- Lịch hẹn: tool GLM + SQLite + nhắc trước 3 tiếng ----------
import sqlite3
import time
from datetime import datetime, timedelta, timezone

VN = timezone(timedelta(hours=7))


def glm_reply(content="", tool=None, args=None, reasoning=None):
    msg = {"role": "assistant", "content": content}
    if tool:
        msg["tool_calls"] = [{"id": "call_1", "type": "function",
                              "function": {"name": tool, "arguments": json.dumps(args, ensure_ascii=False)}}]
    if reasoning:
        msg["reasoning_content"] = reasoning
    return httpx.Response(200, json={"choices": [{"message": msg}]})


def at(hours):
    return (datetime.now(VN) + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")


def rows(db_path):
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    return [dict(r) for r in db.execute("SELECT * FROM appointments ORDER BY id")]


def reminders(mock):
    return [m for m in sent(mock) if "⏰ Nhắc lịch hẹn" in m["text"]]


def wait_for(predicate, seconds=2.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not predicate():
        time.sleep(0.02)
    return predicate()


def test_create_appointment_saves_and_schedules_reminder_3h_before(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_appointment", reasoning="nghĩ...",
                  args={"title": "Đi cà phê với Lan", "start_time": at(5), "place": "Highlands Q1"}),
        glm_reply("Đã lưu lịch hẹn, mình sẽ nhắc trước 3 tiếng nhé!")])
    with TestClient(create_app(settings(db_path=db_path))) as client:
        post(client, event("Tối nay 5 tiếng nữa đi cà phê với Lan ở Highlands Q1 nhé"))
        time.sleep(0.2)
    [row] = rows(db_path)
    assert (row["title"], row["place"], row["chat_id"]) == ("Đi cà phê với Lan", "Highlands Q1", "user1")
    assert row["start_ts"] - row["remind_ts"] == 3 * 3600
    assert row["reminded"] == 0
    second = glm_calls(zalo)[1]["messages"]
    assert second[-2]["tool_calls"][0]["function"]["name"] == "create_appointment"
    assert second[-2]["reasoning_content"] == "nghĩ..."
    tool_result = json.loads(second[-1]["content"])
    assert tool_result["ok"] and tool_result["id"] == row["id"]
    assert "Bây giờ là" in second[0]["content"]
    assert sent(zalo)[-1]["text"] == "Đã lưu lịch hẹn, mình sẽ nhắc trước 3 tiếng nhé!"
    assert not reminders(zalo)


def test_reminder_sent_to_group_when_within_3h_and_only_once(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_appointment", args={"title": "Đi bida", "start_time": at(2)}),
        glm_reply("Ok cả nhóm!")])
    with TestClient(create_app(settings(db_path=db_path))) as client:
        post(client, event("Bot ơi 2 tiếng nữa đi bida", chat_id="g1", chat_type="GROUP", name="Lan"))
        assert wait_for(lambda: reminders(zalo))
        time.sleep(0.2)
    [msg] = reminders(zalo)
    assert msg["chat_id"] == "g1"
    assert msg["text"].startswith("⏰ Nhắc lịch hẹn: Đi bida")
    assert "Đi bida" in msg["text"] and "Hẹn do Lan đặt" in msg["text"] and "còn khoảng 1 tiếng" in msg["text"]
    assert rows(db_path)[0]["reminded"] == 1


def test_reminder_survives_restart(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_appointment", args={"title": "Xem phim", "start_time": at(1)}), glm_reply("Ok")])
    with TestClient(create_app(settings(db_path=db_path, reminder_interval=3600))) as client:
        post(client, event("1 tiếng nữa xem phim"))
    assert not reminders(zalo)  # app tắt trước lượt kiểm tra kế tiếp
    with TestClient(create_app(settings(db_path=db_path))):
        assert wait_for(lambda: reminders(zalo))
    assert reminders(zalo)[0]["text"].startswith("⏰ Nhắc lịch hẹn: Xem phim")


def test_cancel_only_within_same_chat_and_cancelled_not_reminded(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_appointment", args={"title": "Ăn lẩu", "start_time": at(10)}), glm_reply("Ok"),
        glm_reply(tool="cancel_appointment", args={"id": 1}), glm_reply("Không hủy được"),
        glm_reply(tool="list_appointments", args={}), glm_reply("Có 1 lịch"),
        glm_reply(tool="cancel_appointment", args={"id": 1}), glm_reply("Đã hủy")])
    # reminder_interval lớn: scheduler chỉ chạy 1 lượt lúc khởi động, không chen vào giữa lúc tạo và hủy
    with TestClient(create_app(settings(db_path=db_path, reminder_hours=12, reminder_interval=3600))) as client:
        post(client, event("hẹn ăn lẩu", msg_id="1"))
        post(client, event("hủy lịch 1", chat_id="other", msg_id="2"))
        post(client, event("lịch của mình?", msg_id="3"))
        post(client, event("hủy lịch 1", msg_id="4"))
        time.sleep(0.2)
    results = [json.loads(c["messages"][-1]["content"]) for c in glm_calls(zalo)[1::2]]
    assert results[1]["ok"] is False
    assert [a["title"] for a in results[2]["appointments"]] == ["Ăn lẩu"]
    assert results[3] == {"ok": True, "id": 1}
    assert rows(db_path)[0]["cancelled"] == 1
    with TestClient(create_app(settings(db_path=db_path, reminder_hours=12))):  # lịch đang trong khung nhắc
        time.sleep(0.3)
    assert not reminders(zalo)


def test_past_or_invalid_time_rejected(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="create_appointment", args={"title": "Đi chơi", "start_time": at(-1)}), glm_reply("Giờ đã qua"),
        glm_reply(tool="create_appointment", args={"title": "Đi chơi", "start_time": "tối mai"}), glm_reply("Sai")])
    with TestClient(create_app(settings(db_path=db_path))) as client:
        post(client, event("a", msg_id="1"))
        post(client, event("b", msg_id="2"))
    results = [json.loads(c["messages"][-1]["content"]) for c in glm_calls(zalo)[1::2]]
    assert [r["ok"] for r in results] == [False, False]
    assert rows(db_path) == []


def test_tools_not_offered_on_last_round(zalo):
    zalo.post(f"{GLM}/chat/completions").mock(
        side_effect=[glm_reply(tool="list_appointments", args={})] * 4 + [glm_reply("Xong")])
    with TestClient(create_app(settings())) as client:
        post(client, event("lặp"))
    calls = glm_calls(zalo)
    assert len(calls) == 5 and "tools" in calls[0] and "tools" not in calls[-1]
    assert sent(zalo)[-1]["text"] == "Xong"


# ---------- Tóm tắt tin nhắn theo khoảng thời gian ----------
def ms(hours):
    return int((time.time() + hours * 3600) * 1000)


def test_get_messages_returns_only_range_of_this_chat_in_order(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="get_messages", args={"start_time": at(-2)}),
        glm_reply("Tóm tắt: Lan rủ đi ăn, Minh đồng ý.")])
    with TestClient(create_app(settings(db_path=db_path, group_triggers=["tóm tắt"]))) as client:
        g = dict(chat_id="g1", chat_type="GROUP")
        post(client, event("tin cũ 5 tiếng trước", msg_id="1", name="Lan", date=ms(-5), **g))
        post(client, event("tối nay đi ăn lẩu không", msg_id="2", name="Lan", date=ms(-1.5), **g))
        post(client, event("", msg_id="3", name="Lan", date=ms(-1.2), event_name="message.image.received", **g))
        post(client, event("ok đi", msg_id="4", name="Minh", date=ms(-1), **g))
        post(client, event("tin ở chat khác", chat_id="g2", chat_type="GROUP", msg_id="5", date=ms(-1)))
        assert not glm_calls(zalo)  # chưa ai gọi bot
        post(client, event("bot tóm tắt 2 tiếng qua", msg_id="6", name="Hà", date=ms(0), **g))
        time.sleep(0.2)
    result = json.loads(glm_calls(zalo)[1]["messages"][-1]["content"])
    lines = result["messages"].split("\n")
    assert result["ok"] and result["count"] == 4
    assert [line.split("] ", 1)[1] for line in lines] == [
        "Lan: tối nay đi ăn lẩu không", "Lan: [gửi ảnh]", "Minh: ok đi", "Hà: bot tóm tắt 2 tiếng qua"]
    assert "Tóm tắt" in sent(zalo)[-1]["text"]
    system = glm_calls(zalo)[0]["messages"][0]["content"]
    assert "get_messages" in system
    # câu trả lời của bot cũng được lưu, lần tóm tắt sau sẽ thấy
    stored = sqlite3.connect(db_path).execute("SELECT sender_name, is_bot FROM messages ORDER BY id DESC").fetchone()
    assert tuple(stored) == ("Bot", 1)


def test_get_messages_end_time_and_invalid(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="get_messages", args={"start_time": at(-4), "end_time": at(-2)}), glm_reply("A"),
        glm_reply(tool="get_messages", args={"start_time": "hôm qua"}), glm_reply("B")])
    g = dict(chat_id="g1", chat_type="GROUP")
    with TestClient(create_app(settings(db_path=db_path, group_triggers=["tóm tắt"]))) as client:
        post(client, event("sáng nay", msg_id="1", date=ms(-3), **g))
        post(client, event("vừa xong", msg_id="2", date=ms(-0.5), **g))
        post(client, event("tóm tắt khoảng 4-2 tiếng trước", msg_id="3", **g))
        post(client, event("tóm tắt hôm qua", msg_id="4", **g))
    r1 = json.loads(glm_calls(zalo)[1]["messages"][-1]["content"])
    r2 = json.loads(glm_calls(zalo)[3]["messages"][-1]["content"])
    assert r1["count"] == 1 and r1["messages"].endswith("Ted: sáng nay")
    assert r2["ok"] is False


def test_old_messages_purged_after_retention(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    with TestClient(create_app(settings(db_path=db_path, retention_days=7))) as client:
        post(client, event("", msg_id="1", date=ms(-24 * 8), event_name="message.sticker.received", chat_type="GROUP"))
        post(client, event("", msg_id="2", date=ms(-1), event_name="message.sticker.received", chat_type="GROUP"))
        assert wait_for(lambda: len(sqlite3.connect(db_path).execute("SELECT id FROM messages").fetchall()) == 1)


def test_prompt_enforces_respectful_tone_and_group_limitation(zalo):
    with TestClient(create_app(settings())) as client:
        post(client, event("Mày tin tao kill mày không", chat_id="g1", chat_type="GROUP", msg_id="1", name="Tuấn Anh"))
        post(client, event("chào", msg_id="2"))
    group_system = glm_calls(zalo)[0]["messages"][0]["content"]
    private_system = glm_calls(zalo)[1]["messages"][0]["content"]
    for system in (group_system, private_system):
        assert 'xưng "em"' in system and '"anh/chị"' in system and "không gọi \"mày\"" in system
    assert "chỉ chuyển cho em những tin nhắn có @nhắc tên bot" in group_system
    assert "@nhắc tên bot" not in private_system


def test_fixed_replies_are_polite(zalo):
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=httpx.ConnectTimeout("t"))
    with TestClient(create_app(settings())) as client:
        post(client, event("hi", msg_id="1"))
        post(client, event("/reset", msg_id="2"))
    assert [m["text"] for m in sent(zalo)] == [LLM_ERROR_TEXT, "Dạ em đã xóa ngữ cảnh cuộc trò chuyện ạ."]
    assert LLM_ERROR_TEXT.startswith("Dạ em xin lỗi")



# ---------- Xưng hô theo từng người tự báo ----------
def test_set_address_saved_per_sender_and_used_in_every_chat(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="set_address", args={"pronoun": "anh"}), glm_reply("Dạ em nhớ rồi ạ anh Tuấn Anh"),
        glm_reply("Dạ"), glm_reply("Dạ")])
    g = dict(chat_id="g1", chat_type="GROUP")
    with TestClient(create_app(settings(db_path=db_path))) as client:
        post(client, event("@Bot gọi anh là anh nhé", msg_id="1", name="Tuấn Anh", sender="u-ta", **g))
        post(client, event("@Bot chào em", msg_id="2", name="Băng Phương", sender="u-bp", **g))
        post(client, event("chào em", chat_id="u-ta", msg_id="3", name="Tuấn Anh", sender="u-ta"))
    calls = glm_calls(zalo)
    assert json.loads(calls[1]["messages"][-1]["content"]) == {"ok": True, "for": "Tuấn Anh", "call": "anh Tuấn Anh"}
    # Băng Phương nhắn trong nhóm: thấy cách gọi của Tuấn Anh, còn chính Băng Phương vẫn là anh/chị mặc định
    group_system = calls[2]["messages"][0]["content"]
    assert '- Tuấn Anh: gọi là "anh Tuấn Anh"' in group_system and "Người vừa nhắn: Băng Phương" in group_system
    assert "Băng Phương: gọi là" not in group_system
    # Chat 1-1 với Tuấn Anh (chat khác) vẫn nhớ
    assert '- Tuấn Anh: gọi là "anh Tuấn Anh"' in calls[3]["messages"][0]["content"]
    assert sqlite3.connect(db_path).execute("SELECT sender_id, pronoun FROM people").fetchall() == [("u-ta", "anh")]


def test_set_address_custom_name_reset_and_invalid(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="set_address", args={"pronoun": "chị", "name": "Lan"}), glm_reply("Dạ chị Lan"),
        glm_reply(tool="set_address", args={"pronoun": "mày"}), glm_reply("Dạ em không gọi vậy được ạ"),
        glm_reply("Dạ"),
        glm_reply(tool="set_address", args={"pronoun": "anh/chị"}), glm_reply("Dạ"),
        glm_reply("Dạ")])
    with TestClient(create_app(settings(db_path=db_path))) as client:
        post(client, event("gọi em là chị Lan nha", msg_id="1", name="Nguyễn Thị Lan", sender="u-lan"))
        post(client, event("gọi tao là mày", msg_id="2", name="Nguyễn Thị Lan", sender="u-lan"))
        post(client, event("hello", msg_id="3", name="Lan Nguyễn", sender="u-lan"))  # đổi tên Zalo
        post(client, event("thôi gọi như cũ", msg_id="4", name="Lan Nguyễn", sender="u-lan"))
        post(client, event("hello", msg_id="5", name="Lan Nguyễn", sender="u-lan"))
    calls = glm_calls(zalo)
    assert json.loads(calls[3]["messages"][-1]["content"])["ok"] is False
    assert '- Lan Nguyễn: gọi là "chị Lan"' in calls[4]["messages"][0]["content"]
    assert "gọi là" not in calls[7]["messages"][0]["content"].split("Người vừa nhắn")[1]
    assert sqlite3.connect(db_path).execute("SELECT COUNT(*) FROM people").fetchone()[0] == 0



# ---------- Sticker ----------
def zalo_sends(mock):
    return [(c.request.url.path.rsplit("/", 1)[1], json.loads(c.request.content)) for c in mock.calls
            if c.request.url.path.rsplit("/", 1)[1] in ("sendMessage", "sendSticker")]


def test_sticker_sent_after_text_and_recorded(zalo, tmp_path):
    db_path = str(tmp_path / "a.db")
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="send_sticker", args={"name": "cam_on"}), glm_reply("Dạ không có chi ạ 🥰")])
    with TestClient(create_app(settings(db_path=db_path))) as client:
        post(client, event("cảm ơn em nha", chat_id="g1", chat_type="GROUP"))
    assert zalo_sends(zalo) == [
        ("sendMessage", {"chat_id": "g1", "text": "Dạ không có chi ạ 🥰", "parse_mode": "markdown"}),
        ("sendSticker", {"chat_id": "g1", "sticker": STICKERS["cam_on"][0]})]
    last = sqlite3.connect(db_path).execute("SELECT text FROM messages WHERE is_bot = 1").fetchone()[0]
    assert last == "Dạ không có chi ạ 🥰\n(kèm 1 sticker)"


def test_sticker_typed_as_text_becomes_real_sticker_and_not_in_history(zalo):
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply("Dạ em chào anh! 👋\n[gửi sticker: Xin chào, vẫy tay vui vẻ]"), glm_reply("Dạ")])
    with TestClient(create_app(settings())) as client:
        post(client, event("chào em", msg_id="1"))
        post(client, event("hi", msg_id="2"))
    assert zalo_sends(zalo)[:2] == [
        ("sendMessage", {"chat_id": "user1", "text": "Dạ em chào anh! 👋", "parse_mode": "markdown"}),
        ("sendSticker", {"chat_id": "user1", "sticker": STICKERS["xin_chao"][0]})]
    history = glm_calls(zalo)[1]["messages"]
    assert not any("sticker" in str(m.get("content", "")).lower() for m in history[1:])


def test_sticker_only_reply_sends_no_error_text(zalo):
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="send_sticker", args={"name": "xin_chao"}), glm_reply("")])
    with TestClient(create_app(settings())) as client:
        post(client, event("hi"))
    assert zalo_sends(zalo) == [("sendSticker", {"chat_id": "user1", "sticker": STICKERS["xin_chao"][0]})]


def test_sticker_invalid_name_and_max_one_per_turn(zalo):
    zalo.post(f"{GLM}/chat/completions").mock(side_effect=[
        glm_reply(tool="send_sticker", args={"name": "khong_co"}),
        glm_reply(tool="send_sticker", args={"name": "done"}),
        glm_reply(tool="send_sticker", args={"name": "sos"}),
        glm_reply("Xong!")])
    with TestClient(create_app(settings())) as client:
        post(client, event("chốt kèo"))
    results = [json.loads(c["messages"][-1]["content"])["ok"] for c in glm_calls(zalo)[1:]]
    assert results == [False, True, False]
    assert [x for x in zalo_sends(zalo) if x[0] == "sendSticker"] == [
        ("sendSticker", {"chat_id": "user1", "sticker": STICKERS["done"][0]})]


def test_sticker_tool_offered_with_meanings():
    from zalo_agent.app import TOOLS
    tool = next(t for t in TOOLS if t["function"]["name"] == "send_sticker")
    assert tool["function"]["parameters"]["properties"]["name"]["enum"] == list(STICKERS)
    assert "cam_on = Cảm ơn nha" in tool["function"]["description"]
