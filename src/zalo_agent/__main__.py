"""CLI:
    python -m zalo_agent                     chạy server webhook
    python -m zalo_agent setup <PUBLIC_URL>  đăng ký webhook với Zalo (tự thêm /webhook)
    python -m zalo_agent check               kiểm tra bot, webhook và GLM
"""
from __future__ import annotations

import asyncio
import logging
import sys

import httpx
import uvicorn

from .app import create_app
from .zalo import Settings, load_settings, zalo_call


async def run_command(s: Settings, args: list[str]) -> int:
    """Chạy lệnh setup/check; asyncio.run cần một coroutine nên hai lệnh nằm chung ở đây."""
    failed = 0
    async with httpx.AsyncClient() as client:
        me = await zalo_call(client, s.zalo_token, "getMe")
        if not me.get("ok"):
            print(f"✗ getMe lỗi: {me.get('error_code')} {me.get('description')} (kiểm tra ZALO_BOT_TOKEN)")
            return 1
        bot = me["result"]
        print(f"✓ Bot: {bot.get('account_name')} (id {bot.get('id')}, gói {bot.get('account_type')})")
        print(f"  can_join_groups = {bot.get('can_join_groups')}")
        if not bot.get("can_join_groups"):
            print("  ! Bot báo can_join_groups = false: có thể chưa thêm được vào nhóm (xem README).")

        if args[0] == "setup":
            url = args[1].rstrip("/")
            url = url if url.endswith("/webhook") else url + "/webhook"
            if not url.startswith("https://"):
                print("✗ Webhook URL phải là HTTPS công khai (dùng cloudflared/ngrok khi chạy local).")
                return 1
            res = await zalo_call(client, s.zalo_token, "setWebhook",
                                  {"url": url, "secret_token": s.webhook_secret})
            if not res.get("ok"):
                print(f"✗ setWebhook lỗi: {res.get('error_code')} {res.get('description')}")
                return 1
            verification = res["result"].get("verification") or {}
            print(f"{'✓' if verification.get('ok') else '✗'} Đã đăng ký webhook {url}")
            print(f"  verification: {verification.get('outcome')} - {verification.get('hint')}")
            return 0 if verification.get("ok") else 1

        info = (await zalo_call(client, s.zalo_token, "getWebhookInfo")).get("result") or {}
        print(f"{'✓' if info.get('url') else '✗'} Webhook đang đăng ký: {info.get('url') or '(chưa có)'}")
        failed += not info.get("url")
        test = await zalo_call(client, s.zalo_token, "testWebhook")
        result = test.get("result") or {}
        if test.get("ok") and result.get("ok"):
            print(f"✓ testWebhook: {result.get('outcome')}")
        else:
            failed += 1
            print(f"✗ testWebhook: {result.get('outcome') or test.get('error_code')} - "
                  f"{result.get('hint') or test.get('description')}")
        try:
            resp = await client.post(
                f"{s.base_url}/chat/completions", timeout=s.timeout,
                headers={"Authorization": f"Bearer {s.api_key}"},
                json={"model": s.model, "max_tokens": 200, "stream": False,
                      "messages": [{"role": "user", "content": "Trả lời đúng một chữ: OK"}]})
            resp.raise_for_status()
            print(f"✓ GLM {s.model} phản hồi được")
        except httpx.HTTPError as e:
            failed += 1
            status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
            print(f"✗ GLM lỗi: {status} (kiểm tra OPENAI_API_KEY / OPENAI_BASE_URL)")
    return 1 if failed else 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx log URL ở mức INFO, mà URL chứa Bot Token
    s = load_settings()
    problems = []
    if not s.zalo_token:
        problems.append("Thiếu ZALO_BOT_TOKEN")
    if not 8 <= len(s.webhook_secret) <= 256:
        problems.append("ZALO_WEBHOOK_SECRET phải dài 8-256 ký tự")
    if not s.api_key:
        problems.append("Thiếu OPENAI_API_KEY (GLM)")
    if problems:
        print("Cấu hình .env chưa đủ:\n  - " + "\n  - ".join(problems))
        return 1
    args = sys.argv[1:]
    if (args[:1] == ["setup"] and len(args) == 2) or args == ["check"]:
        return asyncio.run(run_command(s, args))
    if args:
        print(__doc__)
        return 2
    uvicorn.run(create_app(s), host=s.host, port=s.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
