/**
 * Nghe tin nhắn NHÓM bằng tài khoản Zalo phụ (zca-js, API không chính thức) và chuyển sang agent.
 *
 * Nghe: chuyển tin NHÓM sang agent (bỏ tin nhắn riêng của tài khoản phụ). Agent chỉ lưu tin của nhóm đã ghép với bot.
 * Làm (theo yêu cầu của agent, cổng ACTION_PORT chỉ mở trong mạng Docker, cùng INGEST_SECRET): tạo bình chọn,
 * nhắc hẹn, ghi chú gốc của Zalo, gửi tin quan trọng/khẩn cấp kèm @All, xem/kick/thêm thành viên (agent đã kiểm tra
 * quyền trưởng/phó nhóm), những thứ Zalo Bot API chính thức không có.
 * Gửi đi làm tăng rủi ro tài khoản phụ bị khóa hơn so với chỉ đọc.
 * Zalo Bot API chính thức chỉ nhận tin có @bot trong nhóm, service này bù phần còn lại để agent tóm tắt đủ.
 * Cảnh báo: zca-js làm trái chính sách Zalo, tài khoản phụ có thể bị khóa. Không dùng tài khoản chính.
 *
 * Lần đầu: tạo QR ở $ZCA_DATA_DIR/qr.png, quét bằng app Zalo của tài khoản phụ.
 * Sau đó phiên đăng nhập lưu ở credentials.json (quyền 600) để restart không phải quét lại.
 * Đăng nhập lại từ đầu: xóa credentials.json rồi restart container.
 */
import { LoginQRCallbackEventType, ThreadType, Urgency, Zalo } from "zca-js";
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

// ---- Hành động theo yêu cầu của agent (chỉ trong mạng Docker nội bộ) ----
const ACTION_PORT = Number(process.env.ACTION_PORT ?? 8791);
const MENTION_ALL = "@All";
Bun.serve({
    port: ACTION_PORT,
    async fetch(req) {
        if (req.method !== "POST" || new URL(req.url).pathname !== "/action")
            return Response.json({ ok: false }, { status: 404 });
        if (req.headers.get("x-ingest-secret") !== INGEST_SECRET) return Response.json({ ok: false }, { status: 403 });
        const b = (await req.json().catch(() => ({}))) as Record<string, any>;
        const group = String(b.thread_id ?? "");
        if (!group) return Response.json({ ok: false, error: "thiếu thread_id" }, { status: 400 });
        try {
            if (b.action === "poll") {
                const r = await api.createPoll(
                    {
                        question: String(b.question),
                        options: (b.options as string[]).map(String),
                        expiredTime: Number(b.expired_ms ?? 0),
                        allowMultiChoices: Boolean(b.allow_multi),
                        allowAddNewOption: Boolean(b.allow_add_option),
                        isAnonymous: Boolean(b.anonymous),
                    },
                    group,
                );
                return Response.json({ ok: true, poll_id: r.poll_id });
            }
            if (b.action === "reminder") {
                await api.createReminder(
                    { title: String(b.title), emoji: b.emoji ?? "⏰", startTime: Number(b.start_ms), repeat: Number(b.repeat ?? 0) },
                    group,
                    ThreadType.Group,
                );
                return Response.json({ ok: true });
            }
            if (b.action === "note") {
                await api.createNote({ title: String(b.title), pinAct: Boolean(b.pin) }, group);
                return Response.json({ ok: true });
            }
            if (b.action === "message") {
                const text = b.mention_all ? `${MENTION_ALL} ${b.text}` : String(b.text);
                await api.sendMessage(
                    {
                        msg: text,
                        urgency: [Urgency.Default, Urgency.Important, Urgency.Urgent][Number(b.urgency ?? 0)] ?? Urgency.Default,
                        mentions: b.mention_all ? [{ uid: "-1", pos: 0, len: MENTION_ALL.length }] : undefined,
                    },
                    group,
                    ThreadType.Group,
                );
                return Response.json({ ok: true });
            }
            if (b.action === "members") {
                const info = (await api.getGroupInfo(group)).gridInfoMap[group];
                if (!info) return Response.json({ ok: false, error: "tài khoản phụ không ở trong nhóm này" }, { status: 404 });
                // currentMems có thể trống với nhóm lớn: lấy uid từ memVerList ("uid_version") rồi hỏi tên
                let members = (info.currentMems ?? []).map((m) => ({ id: m.id, name: m.dName || m.zaloName }));
                if (!members.length) {
                    const ids = (info.memVerList ?? []).map((v) => v.split("_")[0]);
                    const profiles = ids.length ? (await api.getGroupMembersInfo(ids)).profiles : {};
                    members = ids.map((id) => {
                        const p = profiles[id] ?? profiles[`${id}_0`];
                        return { id, name: p?.displayName || p?.zaloName || id };
                    });
                }
                return Response.json({
                    ok: true,
                    name: info.name,
                    creator_id: info.creatorId,
                    admin_ids: info.adminIds ?? [],
                    me: api.getOwnId(),
                    total: info.totalMember,
                    members,
                });
            }
            if (b.action === "kick" || b.action === "add") {
                const id = String(b.member_id ?? "");
                if (!id) return Response.json({ ok: false, error: "thiếu member_id" }, { status: 400 });
                const r = b.action === "kick" ? await api.removeUserFromGroup(id, group) : await api.addUserToGroup(id, group);
                const failed = r.errorMembers ?? [];
                return Response.json({ ok: !failed.length, failed });
            }
            return Response.json({ ok: false, error: "action không hợp lệ" }, { status: 400 });
        } catch (e) {
            console.error(`Action ${b.action} lỗi:`, (e as Error).message);
            return Response.json({ ok: false, error: (e as Error).message }, { status: 502 });
        }
    },
});
console.log(`Cổng hành động nội bộ :${ACTION_PORT}/action`);
