# agent-zalo-bot

Agent AI trả lời tin nhắn **Zalo Bot** (chat 1-1 và **nhóm chat**) qua **webhook**, dùng model **DeepSeek** (`deepseek/deepseek-v4.1-flash`, OpenAI-compatible qua GreenNode). Đây là cùng cấu hình với `agent-search-job` và `agent-assistant-graduation`.

```
Người dùng Zalo ──► Zalo Bot Platform ──POST /webhook──► FastAPI (trả 200 ngay)
                                                          │ nền: sendChatAction "typing"
                                                          │      GLM /chat/completions
Người dùng Zalo ◄── sendMessage(chat.id) ◄────────────────┘
```

- Webhook kiểm tra header `X-Bot-Api-Secret-Token` (so sánh hằng thời gian) và trả 403 nếu sai.
- Trả 2xx ngay rồi mới gọi GLM ở nền. Zalo đánh dấu webhook `unreachable` nếu phản hồi chậm.
- Mỗi cuộc trò chuyện (`chat.id`) có lịch sử riêng (mặc định 20 tin) và được trả lời lần lượt. Tin nhắn bị gửi trùng `message_id` chỉ xử lý một lần.
- **Nhóm** (`chat_type = GROUP`, Beta): bot trả lời vào `chat.id` của nhóm. Mỗi tin nhắn được gắn tên người gửi (`Lan: ...`) để GLM biết ai đang nói. Có thể giới hạn bằng `GROUP_TRIGGERS`.
- Câu trả lời dài được cắt thành nhiều tin, mỗi tin ≤ 2000 ký tự. Gửi với `parse_mode=markdown`.
- **Xưng hô**: Zalo không cho biết giới tính, nên mặc định bot xưng "em" và gọi "anh/chị + tên". Ai muốn được gọi khác thì tự báo, ví dụ "gọi anh là anh nhé" hoặc "em là chị Lan". GLM gọi tool `set_address` để lưu cách gọi theo `id` Zalo của người đó, dùng cho mọi nhóm và chat 1-1. Mỗi người chỉ đặt được cho chính mình. Nói "gọi như cũ" thì bot quay về "anh/chị".
- **Giọng vui nhộn + sticker**: bot trả lời trẻ trung, có đùa nhẹ và emoji, nhưng vẫn lễ phép. Khi hợp ngữ cảnh (chào hỏi, cảm ơn, chốt kèo, rủ ăn...), GLM gọi tool `send_sticker` để gửi kèm 1 sticker ngay sau tin chữ. Sticker lấy từ bộ miễn phí "Zapy Chuyện Thường Ngày" (14 sticker, mã lấy tại `https://stickers.zaloapp.com/oa/detail?cid=<id bộ>`, khai báo trong `STICKERS` ở `app.py`). Mỗi sticker cũng tính vào hạn mức tin nhắn.
- Lệnh `/reset` xóa ngữ cảnh cuộc trò chuyện. Tin nhắn đã lưu để tóm tắt và lịch hẹn không bị xóa.
- **Lịch hẹn**: ví dụ "tối thứ 7 này 7h đi ăn lẩu ở Haidilao nhé". GLM gọi tool `create_appointment` và lưu lịch vào SQLite. **Trước giờ hẹn 3 tiếng**, bot tự nhắn nhắc vào đúng cuộc trò chuyện đó (1-1 hoặc nhóm). Lời nhắc là tin nhắn nhóm thường, không tag `@All` được: Zalo Bot API không có tham số mention, đã thử `mentions`/`entities`/`mention_all` và đều bị bỏ qua. Người tắt thông báo nhóm sẽ không nhận chuông. Đặt lịch khi chỉ còn dưới 3 tiếng thì bot nhắc ngay. Có thể hỏi "lịch hẹn của mình?" (`list_appointments`) hoặc "hủy lịch 2" (`cancel_appointment`). Mỗi cuộc trò chuyện chỉ thấy và hủy được lịch của chính nó. Lịch nằm trên volume `data/`, nên restart container vẫn nhắc đúng giờ.
- **Tóm tắt tin nhắn**: mọi tin nhắn bot nhận được (chữ, link, và dạng mô tả `[gửi ảnh]`, `[gửi tệp] ...`) đều được lưu kèm tên người gửi và thời gian. Ví dụ "tóm tắt nhóm từ sáng tới giờ" hoặc "tóm tắt 3 tiếng qua": GLM tự quy đổi ra mốc giờ, gọi `get_messages(start_time, end_time)` rồi tóm tắt theo ý chính, quyết định và việc cần làm. Mỗi lần lấy tối đa 600 tin hoặc 60.000 ký tự, ưu tiên tin mới nhất. Tin nhắn tự xóa sau **7 ngày** (`MESSAGE_RETENTION_DAYS`).
  - Bot chỉ tóm tắt được tin nhắn mà webhook đã nhận. **Trong nhóm, Zalo chỉ gửi cho bot các tin có nhắc tên bot** (đã kiểm chứng 01/12/2026), nên tóm tắt nhóm chỉ gồm các tin đó. Chat 1-1 thì có đủ tin.
- Ảnh, sticker, thoại, tệp: chat 1-1 nhận một câu báo "chỉ đọc được chữ", còn trong nhóm thì bỏ qua.

## Tính năng cho nhóm

Trong nhóm phải **nhắc tên bot** (`@Tên bot`) thì bot mới nhận được tin. Bot không tag được ai, vì Zalo Bot API không hỗ trợ mention.

| Tính năng | Ví dụ |
|---|---|
| Bình chọn | `@Bot tạo bình chọn tối nay ăn gì: phở, lẩu, nướng, hạn 18h` → `@Bot chọn 2` / `@Bot chọn lẩu` (mỗi người 1 phiếu, đổi được). Hết hạn bot tự công bố kết quả. |
| Điểm danh lịch hẹn | `@Bot em đi` / `@Bot em không đi` / `@Bot để em xem`. Lời nhắc trước 3 tiếng có ghi danh sách ai đi. |
| Nhắc việc | `@Bot 9h sáng mai nhắc Minh nộp báo cáo`, `@Bot 8h thứ 2 hàng tuần nhắc họp`, `@Bot ngày 5 hàng tháng nhắc đóng quỹ` (một lần, hằng ngày, thứ 2 đến thứ 6, hằng tuần, hằng tháng) |
| Sinh nhật | `@Bot sinh nhật em 12/3`, `@Bot sinh nhật Minh 5/7`. Nhắc cả nhóm lúc 20:00 tối hôm trước, chúc mừng kèm sticker lúc 08:00 đúng ngày. |
| Quay số | `@Bot chọn 1 người trả tiền nước: Lan, Minh, Phương`, `@Bot chia 8 người thành 2 đội`, tung xu, xúc xắc. Dùng số ngẫu nhiên thật (`secrets`), GLM không tự nghĩ ra kết quả. |
| Đố vui | `@Bot đố đi` → `@Bot đáp án là Hà Nội` (so khớp không phân biệt dấu, người trả lời đúng đầu tiên được 1 điểm), `@Bot bảng xếp hạng tuần` |
| Sổ tay nhóm | `@Bot ghi nhớ: pass wifi nhà Lan là abc123` → `@Bot pass wifi nhà Lan?` |
| Thời tiết | `@Bot thời tiết Hà Nội hôm nay?`, `@Bot mai Phú Nhuận có mưa không?`, `@Bot Quận 7 chiều nay nóng không?`: theo thành phố hoặc quận/huyện, hôm nay hoặc tới 6 ngày tới (Open-Meteo, miễn phí, không cần key). Quận trùng tên được lọc theo tỉnh/thành; nơi không tìm được theo tên (vd Quận 7) thì GLM dùng tọa độ ước lượng. |
| Bản tin sáng | `@Bot bật bản tin sáng 7h ở Hà Nội`: mỗi sáng GLM viết lời chào hợp với thứ trong tuần, thời tiết kèm lời khuyên (ô, áo mưa, kem chống nắng...), việc trong ngày, sinh nhật và một câu chúc |
| Tổng kết tuần | `@Bot bật tổng kết tuần tối chủ nhật 20h`: lịch hẹn, bình chọn, nhắc việc tuần tới, người dẫn đầu đố vui |
| Đố vui hằng ngày | `@Bot bật đố vui mỗi ngày lúc 12h`: ra câu mới và công bố đáp án câu chưa ai giải |

Bản tin sáng, tổng kết tuần và đố vui hằng ngày **mặc định tắt**, bật riêng cho từng nhóm, vì mỗi tin tự động đều tính vào hạn mức 3.000 tin/tháng của gói miễn phí. Xem cài đặt hiện tại: `@Bot cài đặt tin tự động của nhóm?`

Cấu trúc code: `core.py` chứa phần dùng chung (đăng ký tool/job, gửi tin, gọi GLM). Mỗi tính năng nằm trong `features/*.py` và tự đăng ký tool cho GLM, job chạy nền và bảng SQLite. `app.py` gồm webhook, vòng gọi tool và scheduler.

## Nghe đủ tin nhóm bằng tài khoản Zalo phụ (tùy chọn)

Zalo Bot API chỉ gửi cho bot các tin có `@bot`. Service `listener/` (Bun + [zca-js](https://github.com/RFS-ADRENO/zca-js) 2.4.0) đăng nhập bằng **một tài khoản Zalo phụ** đã được thêm vào nhóm. Nó nhận mọi tin trong nhóm rồi đẩy sang `POST /internal/ingest` (có header `X-Ingest-Secret`). Nhờ vậy tính năng tóm tắt có đủ tin.

> ⚠️ zca-js là API **không chính thức**, làm trái chính sách Zalo, và tài khoản phụ **có thể bị khóa**. Không dùng tài khoản chính. Hãy báo cho thành viên nhóm biết tin nhắn được lưu (7 ngày) để bot tóm tắt.

- **Chỉ đọc:** listener không gửi tin, và bỏ qua tin nhắn riêng của tài khoản phụ. Bot vẫn trả lời bằng Zalo Bot API chính thức.
- **Chức năng gốc của Zalo (nhóm đã ghép):** tài khoản phụ tạo **bình chọn**, **nhắc hẹn** (một lần, hằng ngày, hằng tuần, hằng tháng) và **ghi chú ghim** bằng chức năng gốc của Zalo, đồng thời gửi **thông báo quan trọng/khẩn cấp kèm `@All`** (`send_announcement`). Lời nhắc lịch hẹn và nhắc việc cũng được gửi kèm `@All`, nên người tắt thông báo nhóm vẫn nhận được. Agent gọi `POST /action` của listener (chỉ trong mạng Docker, cùng `INGEST_SECRET`). Nhóm chưa ghép, listener tắt hoặc lỗi thì bot tự dùng cách cũ (lưu SQLite, gửi tin chữ). Lưu ý: tài khoản phụ phải gửi đi, nên rủi ro bị khóa cao hơn so với chỉ đọc.
- **Thành viên (nhóm đã ghép):** `@Bot ai trong nhóm?` cho mọi người xem danh sách kèm trưởng/phó nhóm. `@Bot kick Minh Hoàng` và `@Bot add lại Minh Hoàng` chỉ **trưởng hoặc phó nhóm** (theo Zalo) dùng được. Người ra lệnh được nhận diện qua cùng một tin @bot ở cả hai phía, không dựa vào tên tự xưng. Kick phải **xác nhận ở tin nhắn sau** (hiệu lực 5 phút), không kick được trưởng/phó nhóm và tài khoản phụ, và mọi lần kick/thêm đều được ghi nhật ký. Tài khoản phụ phải là trưởng/phó nhóm thì Zalo mới cho kick.
- **Trưởng/phó nhóm là ưu tiên số 1:** bot nhận ra trưởng/phó nhóm theo danh sách quản trị của Zalo (cache 2 phút) và làm theo lệnh của họ ngay, không hỏi lý do. Nếu lệnh mâu thuẫn với thành viên thường thì theo trưởng/phó nhóm. Lệnh lâu dài (`từ giờ trả lời ngắn thôi`, `không gửi sticker nữa`) được lưu thành **quy định nhóm** (`add_group_rule` / `list_group_rules` / `delete_group_rule`) và luôn được đưa vào prompt. Giới hạn vẫn giữ: không xúc phạm hay quấy rối, không lộ bí mật hay dữ liệu riêng, không phạm pháp; kick vẫn hỏi xác nhận 1 lần.
- **Chỉ lưu nhóm có bot:** tài khoản phụ có thể ở nhiều nhóm khác. Với nhóm chưa ghép, agent chỉ giữ tạm những tin có nhắc tên bot (để ghép nhóm) và tự xóa sau 10 phút. Tin của các nhóm không có bot không bao giờ được lưu. Tin do chính tài khoản phụ gửi trong nhóm đã ghép vẫn được lưu.
- **Tự ghép nhóm:** zca-js và Zalo Bot dùng hai hệ ID khác nhau. Khi có một tin `@bot` xuất hiện ở cả hai phía (cùng nội dung, lệch nhau dưới 120 giây), agent tự ghép hai ID, chuyển các tin đã lưu sang nhóm của bot và bỏ bản trùng. Vì vậy, sau khi thêm tài khoản phụ vào nhóm, chỉ cần một người `@bot` một lần.
- **Lưu đăng nhập:** phiên đăng nhập nằm ở `data/zca/credentials.json` (quyền 600). Ai đọc được file này là vào được tài khoản phụ.

```bash
# .env: thêm INGEST_SECRET (≥16 ký tự), dùng chung cho app và listener
docker compose -f compose.yaml -f compose.tunnel.override.yaml --profile zca up -d --build
docker compose logs -f listener      # lần đầu: QR ở data/zca/qr.png, quét bằng app Zalo của tài khoản PHỤ
rm data/zca/credentials.json && docker compose restart listener   # đăng nhập lại từ đầu
```

Nếu tài khoản phụ mở Zalo Web ở nơi khác, listener sẽ bị ngắt và tự khởi động lại.

## 1. Tạo bot và lấy token

1. Trong app Zalo, tìm OA **Zalo Bot Manager** và chọn **Tạo bot**. Tên bot phải bắt đầu bằng `Bot`, ví dụ `Bot MyShop`.
2. Zalo gửi **Bot Token** qua tin nhắn. Điền token vào `ZALO_BOT_TOKEN`.

## 2. Cài đặt

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp .env.example .env
```

Điền vào `.env`:

| Biến | Giá trị |
|---|---|
| `ZALO_BOT_TOKEN` | Token từ bước 1 |
| `ZALO_WEBHOOK_SECRET` | `python3 -c 'import secrets; print(secrets.token_urlsafe(24))'` |
| `OPENAI_API_KEY` | Key GLM, lấy giống `agent-assistant-graduation/.env` |
| `GROUP_TRIGGERS` | (tùy chọn) ví dụ `@Bot MyShop,bot ơi` |

## 3. Chạy và đăng ký webhook

Zalo chỉ gọi được **URL HTTPS công khai**. Khi chạy ở máy local, dùng Cloudflare Tunnel:

```bash
.venv/bin/python -m zalo_agent                          # terminal 1: server ở 127.0.0.1:8790
cloudflared tunnel --url http://localhost:8790          # terminal 2: in ra https://xxx.trycloudflare.com
.venv/bin/python -m zalo_agent setup https://xxx.trycloudflare.com   # gọi getMe + setWebhook
.venv/bin/python -m zalo_agent check                    # getMe, getWebhookInfo, testWebhook, GLM
```

`setup` tự thêm `/webhook`, in thông tin bot (kèm `can_join_groups`) và kết quả `verification` mà Zalo trả về. `check` in ✓ hoặc ✗ cho từng phần và trả mã thoát khác 0 nếu có lỗi. Lưu ý: `testWebhook` bị giới hạn số lần gọi mỗi ngày (lỗi 426).

URL của quick tunnel đổi mỗi lần chạy lại `cloudflared`, nên mỗi lần đổi phải chạy lại `setup`. Khi deploy lâu dài, dùng tunnel có tên hoặc domain riêng (xem mục 5).

## 4. Thêm bot vào nhóm chat Zalo

Tài liệu Zalo xác nhận bot làm việc được với nhóm (**Beta**). Gói miễn phí cho tối đa **3 nhóm**, 50 người dùng và 3.000 tin nhắn mỗi tháng. Tuy vậy, tài liệu **không mô tả cách thêm bot vào nhóm**. Hãy làm như sau và kiểm tra:

1. Chạy `python -m zalo_agent check` và xem dòng `can_join_groups`.
   - Nếu `false`: mở **Zalo Bot Creator** (OA Zalo Bot Manager → menu) → chọn bot → **Thiết lập**, tìm tùy chọn cho phép bot vào nhóm.
2. Trong app Zalo, mở nhóm → **Thêm thành viên** → tìm tên bot (`Bot ...`) và thêm vào.
3. Nhắn trong nhóm. Log server sẽ hiện `Nhận message.text.received ... (GROUP)`, nghĩa là webhook đã nhận được sự kiện từ nhóm.
4. Nếu chỉ nhận được tin nhắn có nhắc tên bot, hoặc muốn bot chỉ trả lời khi được gọi, đặt `GROUP_TRIGGERS`. Tin nhắn không có từ kích hoạt vẫn được lưu làm ngữ cảnh.

Một số mã lỗi khi gửi tin: `422` là bot không được phép gửi tới `chat_id` đó (ví dụ bot đã bị xóa khỏi nhóm), `429` là đã hết hạn mức tin nhắn của tháng. Các lỗi này được ghi vào log.

## 5. Deploy bằng Docker

```bash
docker compose up -d --build     # cổng 127.0.0.1:8790, đặt sau Nginx hoặc Cloudflare Tunnel (HTTPS)
docker compose exec app python -m zalo_agent setup https://zalo-bot.your-domain.com
```

Trên VM `ssh.vude030944.site`, app chạy ở `~/anhpt16/agent-zalo-bot` và dùng chung Cloudflare Tunnel với `agent-search-job`. URL công khai là `https://zalo-bot.bwiuta.io.vn`:

```bash
docker compose -f compose.yaml -f compose.tunnel.override.yaml up -d --build
docker compose exec app python -m zalo_agent setup https://zalo-bot.bwiuta.io.vn
docker compose exec app python -m zalo_agent check
```

## Test

```bash
.venv/bin/pytest -q
```

Các test gửi webhook thật vào app, còn Zalo Bot API và GLM được giả lập bằng `respx`.
