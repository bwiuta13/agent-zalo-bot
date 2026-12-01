"""Kiểm tra /webhook qua app thật, giả lập Zalo Bot API và GLM bằng respx."""
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from zalo_agent.app import LLM_ERROR_TEXT, create_app
from zalo_agent.zalo import ZALO_API, Settings

TOKEN = "123:abc"
SECRET = "secret-token-123"
GLM = "https://glm.test/v1"


def settings(**kw) -> Settings:
    base = dict(zalo_token=TOKEN, webhook_secret=SECRET, base_url=GLM, api_key="k", model="z-ai/glm-5.3",
                timeout=5, group_triggers=[], history_messages=20, system_prompt="", host="", port=0)
    return Settings(**{**base, **kw})


def event(text, chat_id="user1", chat_type="PRIVATE", msg_id="m1", name="Ted", event_name="message.text.received"):
    return {"event_name": event_name, "message": {
        "message_id": msg_id, "date": 1, "message_type": "CHAT_TEXT",
        "from": {"id": "user1", "display_name": name, "is_bot": False},
        "chat": {"id": chat_id, "chat_type": chat_type}, "text": text}}


@pytest.fixture
def zalo():
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{ZALO_API}/bot{TOKEN}/sendChatAction").respond(json={"ok": True})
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
    assert body["model"] == "z-ai/glm-5.3"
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
