/**
 * Nghe tin nhắn NHÓM bằng tài khoản Zalo phụ (zca-js, API không chính thức) và chuyển sang agent.
 *
 * Chỉ đọc: không gửi tin, không xử lý tin nhắn riêng của tài khoản phụ. Tin nhóm do chính tài khoản phụ gửi
 * vẫn được chuyển (đó cũng là nội dung nhóm). Agent chỉ lưu tin của nhóm đã ghép với bot.
 * Zalo Bot API chính thức chỉ nhận tin có @bot trong nhóm, service này bù phần còn lại để agent tóm tắt đủ.
 * Cảnh báo: zca-js làm trái chính sách Zalo, tài khoản phụ có thể bị khóa. Không dùng tài khoản chính.
 *
 * Lần đầu: tạo QR ở $ZCA_DATA_DIR/qr.png, quét bằng app Zalo của tài khoản phụ.
 * Sau đó phiên đăng nhập lưu ở credentials.json (quyền 600) để restart không phải quét lại.
 * Đăng nhập lại từ đầu: xóa credentials.json rồi restart container.
 */
import { LoginQRCallbackEventType, ThreadType, Zalo } from "zca-js";
import { existsSync, readFileSync, rmSync, writeFileSync } from "node:fs";

const DATA_DIR = process.env.ZCA_DATA_DIR ?? "/data";
const CREDENTIALS = `${DATA_DIR}/credentials.json`;
const QR_PATH = `${DATA_DIR}/qr.png`;
const INGEST_URL = process.env.INGEST_URL ?? "http://app:8790/internal/ingest";
const INGEST_SECRET = process.env.INGEST_SECRET ?? "";

if (INGEST_SECRET.length < 16) {
    console.error("Thiếu INGEST_SECRET (ít nhất 16 ký tự, giống trong .env của agent)");
    process.exit(1);
}

const zalo = new Zalo({ selfListen: true, checkUpdate: false, logging: false });

const api = existsSync(CREDENTIALS)
    ? await zalo.login(JSON.parse(readFileSync(CREDENTIALS, "utf8")))
    : await zalo.loginQR({ qrPath: QR_PATH }, async (event) => {
          switch (event.type) {
              case LoginQRCallbackEventType.QRCodeGenerated:
                  await event.actions.saveToFile(QR_PATH);
                  console.log(`[QR] Đã tạo mã QR ở ${QR_PATH}. Quét bằng app Zalo của TÀI KHOẢN PHỤ (hết hạn sau ~1 phút).`);
                  break;
              case LoginQRCallbackEventType.QRCodeExpired:
                  console.log("[QR] Mã hết hạn, tạo mã mới...");
                  event.actions.retry();
                  break;
              case LoginQRCallbackEventType.QRCodeScanned:
                  console.log(`[QR] ${event.data.display_name} đã quét, bấm xác nhận đăng nhập trên điện thoại.`);
                  break;
              case LoginQRCallbackEventType.QRCodeDeclined:
                  console.log("[QR] Đăng nhập bị từ chối trên điện thoại, tạo mã mới...");
                  event.actions.retry();
                  break;
              case LoginQRCallbackEventType.GotLoginInfo:
                  writeFileSync(CREDENTIALS, JSON.stringify(event.data), { mode: 0o600 });
                  rmSync(QR_PATH, { force: true });
                  console.log("[QR] Đăng nhập xong, đã lưu phiên đăng nhập.");
                  break;
          }
      });

console.log(`Đã đăng nhập tài khoản phụ ${api.getOwnId()}`);

api.listener.on("message", async (msg) => {
    if (msg.type !== ThreadType.Group) return;
    const d = msg.data;
    const c = d.content as string | { title?: string; href?: string };
    const title = typeof c === "object" && c ? (c.title ?? "") : "";
    const text =
        typeof c === "string"
            ? c
            : ({
                  "chat.photo": `[gửi ảnh] ${title}`,
                  "chat.sticker": "[gửi sticker]",
                  "chat.voice": "[gửi tin nhắn thoại]",
                  "share.file": `[gửi tệp] ${title}`,
                  "chat.recommended": `[gửi link] ${title} ${typeof c === "object" && c ? (c.href ?? "") : ""}`,
              } as Record<string, string>)[d.msgType] ?? `[${d.msgType}]`;
    try {
        const res = await fetch(INGEST_URL, {
            method: "POST",
            headers: { "content-type": "application/json", "x-ingest-secret": INGEST_SECRET },
            body: JSON.stringify({
                thread_id: msg.threadId,
                sender_id: d.uidFrom,
                sender_name: d.dName,
                text: text.trim(),
                ts: Number(d.ts),
            }),
        });
        if (!res.ok) console.error(`Agent từ chối tin nhắn: HTTP ${res.status}`);
    } catch (e) {
        console.error(`Không gửi được tin sang agent: ${(e as Error).message}`);
    }
});
api.listener.on("connected", () => console.log("Đã kết nối, đang nghe tin nhắn nhóm"));
api.listener.on("error", (e: unknown) => console.error("Listener lỗi:", (e as Error)?.message ?? e));
api.listener.on("closed", (code: number, reason: string) => {
    // Vd 3000: tài khoản phụ vừa mở Zalo Web ở nơi khác. Thoát để Docker khởi động lại.
    console.error(`Listener đóng (${code}) ${reason}`);
    process.exit(1);
});
api.listener.start({ retryOnClose: true });
