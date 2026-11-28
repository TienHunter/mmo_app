# Đề xuất cải tiến upload TikTok

Ngày: 2026-11-28
Baseline: commit `fd0b456`, branch `feat/jobs-kill-cookie-guard`, 101 test OK.
Nguồn tham chiếu: reverse engineering `AutomationTool-0.1.0-portable.zip`
(`automation-tool.exe`, Rust). Chỉ lấy ý tưởng thiết kế; không copy code/binary.

Đọc trước khi làm: `CLAUDE.md`, `TRANG_THAI_DU_AN.md`,
`NOTES_SELECTOR_LOCALIZATION.md`, `FLOW_UPLOAD_TIKTOK.md`.

## 0. Những gì tool RE làm ở bước upload

- Mở `https://www.tiktok.com/tiktokstudio/upload`.
- Caption nhập vào `.public-DraftEditor-content`.
- Nút đăng ưu tiên `[data-e2e="post_video_button"]`; regex text đa ngữ ~20 locale.
- Dialog "Continue to post?" / content-check: regex đa ngữ, bấm "Post now"
  (EN/VI/ES/PT/FR/DE/IT/ID/MS/NL/PL/TR/FIL/...).
- Xác nhận thành công bằng text trang (`scheduled`,
  `se ha|ha sido publicado|programado`) **và** danh sách post ở
  `tiktokstudio/content`, không chỉ URL.
- Hỗ trợ đặt lịch TikTok: `[data-e2e="schedule_container"]`,
  `input[name=postSchedule][value=schedule]`, `[aria-label="Select date"]`,
  giờ HH:MM, timezone của browser.
- Kiểm tra exit IP của profile theo region trước khi đăng.

## 1. Bất biến phải giữ

- Upload TikTok luôn qua GPM profile.
- `is_test=1` không bao giờ được đăng.
- Tài khoản inactive vẫn tải/cắt; chỉ chặn tạo upload task, mở profile, đăng.
- DB lưu UTC; UI hiển thị UTC+7.
- SQL gom ở `UIRepository`; nghiệp vụ ở `application.py` / `services.py`.
- Job idempotency key ổn định.
- Không thêm RSS fallback; WebSub chỉ một scheduler renew.

## 2. P0 — nên sửa trước

### P0.1 Dialog xác nhận đa ngôn ngữ

Hiện tại: `UploadHandler._confirm_tiktok_post_if_needed`
(`mmo_app/services.py:2532`) chỉ khớp:

```text
^(Post now|Đăng ngay|Tiếp tục đăng)$
```

Profile dùng UI Tây Ban Nha/Bồ Đào Nha/Nhật... gặp "Publicar ahora" /
"Publicar agora" sẽ không được bấm, job treo tới timeout 150 giây.

Sửa:
- Mở rộng regex theo danh sách locale của RE.
- Thêm fallback cấu trúc: nếu `div.TUXModal[role="dialog"]` đang hiện và có
  `button.TUXButton--primary` thì click; text chỉ dùng để log.
- Bắt cả dialog content-check và bấm lại nút đăng một lần.
- Gọi handler trong vòng poll chờ kết quả, không gọi một lần rồi thôi.

Test: fake page có dialog tiếng Tây Ban Nha → click đúng; không có dialog →
không click.

### P0.2 Xác nhận đăng thành công, không chỉ URL

Hiện tại: `mmo_app/services.py:1992-1999` chờ
`page.wait_for_url(r"^(?!.*\/upload).*$")`.

Hai lỗi:
- TikTok báo lỗi nhưng URL vẫn `/upload` → timeout, job fail dù có thể đã đăng.
- Page crash sang `about:blank` → regex khớp → đánh dấu completed giả.

Sửa: hàm poll 500 ms tới deadline:
- Mỗi vòng check OOM/crash (`_raise_if_tiktok_browser_oom`).
- Thành công khi URL rời `/upload` **và** có ít nhất một tín hiệu:
  toast/modal thành công, text đa ngữ, hoặc mở `tiktokstudio/content` xác nhận
  post tồn tại.
- Hết thời gian mà không xác nhận được: `ManualAction`, không auto-retry.
- Không trả về completed khi page là `about:blank`.

Test: fake page URL đổi + có success; URL đổi nhưng không có success → fail;
crash → fail; OOM giữa vòng poll → TikTokBrowserOutOfMemory.

### P0.3 Chống đăng trùng khi retry

Job timeout/fail rồi retry có thể đăng lần 2. Trước khi upload:
- Mở `https://www.tiktok.com/tiktokstudio/content`.
- Đọc N post gần nhất (N nhỏ, ví dụ 10).
- So caption/title với task hiện tại (dòng đầu caption, kèm `(part)`).
- Khớp: coi như đã đăng, set `upload_tasks.status='completed'`,
  `posted_at=utc_now()`, cập nhật `media_items`; không upload lại.
- Không đọc được danh sách: tiếp tục upload bình thường, log WARNING.

Lưu ý: so khớp mờ có thể false positive; chỉ so phần title + `(part)`, không
so toàn bộ hashtag.

## 3. P1

### P1.1 Selector editor caption

`_find_tiktok_caption_editor` (`mmo_app/services.py:2421`) đang ưu tiên
`[contenteditable="true"]` chung, dễ gõ nhầm ô search/comment.

Thêm `.public-DraftEditor-content` lên đầu danh sách (RE xác nhận đây là editor
caption thật); giữ các selector cũ làm fallback.

### P1.2 Region cho từng tài khoản (GPM profile)

Mục tiêu: không đăng khi exit IP của profile không đúng quốc gia mong muốn.
Đây là guard; **không** tự đổi proxy/locale — cấu hình đó nằm trong GPM Login.

DB:
- `schema.sql`: thêm `region TEXT NOT NULL DEFAULT ''` vào `tiktok_accounts`.
- `mmo_app/database.py`: thêm `"region": "TEXT NOT NULL DEFAULT ''"` vào
  `account_additions`; bump `SCHEMA_VERSION` (đang 9).
- `TRANG_THAI_DU_AN.md` đang ghi SCHEMA_VERSION 8 — cập nhật luôn.

UI/repository:
- `mmo_app/ui/dialogs/account_dialog.py`: ô Region (ISO-2, upper) cạnh
  GPM Profile ID; validate 2 ký tự hoặc để trống.
- `mmo_app/ui/pages/accounts_page.py`: hiện region trên card; clone copy region.
- `mmo_app/ui/services/repository.py`: thêm `region` vào `add_account` /
  `update_account` và câu SQL tương ứng.

Upload:
- Query task thêm `t.region` (`mmo_app/services.py:1829`).
- Truyền `expected_region` vào `_playwright_upload` (`:1884`, `:1928`).
- Sau khi connect CDP, trước khi mở tab upload: mở tab phụ, đọc JSON từ
  `https://ipwho.is/` (fallback `https://api.country.is/`), lấy
  `country_code`/`country`, đóng tab.
- Region trống: bỏ qua.
- Mismatch hoặc không xác định được IP: `ManualAction("TikTok: sai region ...")`.
- Manual upload: lấy region theo `account_id`.
- Không hardcode proxy `127.0.0.1:8888` như RE.

Test:
- Region khớp → cho upload.
- Region lệch → ManualAction, không mở tab upload.
- Region trống → skip check.
- Cả 2 dịch vụ lỗi → ManualAction (fail-closed).

### P1.3 Hashtag fallback báo sai

`_select_first_hashtag_suggestion` (`mmo_app/services.py:2200`) trả `True` sau
khi bấm Enter dù không thấy popup, khiến log ghi "đã chọn hashtag" sai.
Trả `False` hoặc trạng thái `"enter"` để caller log đúng.

### P1.4 Tự cập nhật yt-dlp/cloudflared (học từ RE)

RE làm:
- Kiểm tra GitHub release tối đa 1 lần/ngày.
- yt-dlp: tải `SHA2-256SUMS` của đúng tag, lấy hash dòng `yt-dlp.exe`, tải
  asset, verify SHA-256 trước khi thay. Sai hash thì giữ bản cũ và log WARNING.
- cloudflared: tải official `cloudflared-windows-amd64.exe`, verify trước khi
  thay (SHA-256 và/hoặc chữ ký Authenticode Cloudflare).
- Tải file `.tmp`, verify xong mới rename đè; lỗi mạng/hash sai không làm hỏng
  bản đang chạy. Không thay file khi job đang chạy.

MMO App hiện tại: `services.py:316`, `:372`, `:485` dùng `import yt_dlp`.
Bản PyInstaller đóng gói module nên không thể thay module đang chạy. Chọn một:

- **A (khuyến nghị nếu muốn parity):** thêm `bin/yt-dlp.exe`, DownloadHandler
  ưu tiên chạy binary qua subprocess, fallback Python module. Updater chỉ thay
  binary. Sau khi thay chạy `yt-dlp --version` để xác nhận. Vẫn phải cấu hình
  JS runtime (`--js-runtimes`) như hiện tại.
- **B (ít việc):** giữ module, chỉ cập nhật yt-dlp theo build app mới; không
  auto-update binary.

Cloudflared chỉ áp dụng nếu chọn quick tunnel ở mục P2. An toàn:
- Whitelist URL: `github.com/yt-dlp/yt-dlp`,
  `github.com/cloudflare/cloudflared`.
- Timeout, giới hạn tần suất, lưu version/hash đã verify, không downgrade.
- Không update khi có job đang lease; lỗi thì giữ bản cũ.
- Có setting bật/tắt (mặc định tắt cho tới khi test xong).

Test: mock HTTP; hash sai → reject; mạng lỗi → giữ bản cũ; replace atomic;
không update khi job đang chạy.

## 4. P2 — dọn dẹp / parity

- `_wait_for_tiktok_upload_form` (`mmo_app/services.py:2390`) không được gọi.
  Xóa.
- `FLOW_UPLOAD_TIKTOK.md` lỗi thời: nói caption chỉ hashtag, URL
  `tiktok.com/upload?lang=en`; code hiện dùng caption đầy đủ và
  `tiktokstudio/upload`. Cập nhật hoặc rút gọn.
- Diagnostics (`_diagnose_tiktok_upload_page`, `:2498`) đang EN/VI. Chuyển sang
  `data-e2e` + URL + cấu trúc DOM; text chỉ để log.
- Xem lại toàn bộ text selector theo `NOTES_SELECTOR_LOCALIZATION.md`.
- `scheduled_at` có trong schema/queue nhưng pipeline không set và upload bỏ
  qua (`schema.sql:51`, `_route_uploads`). Nếu cần hẹn giờ:
  - phương án nhỏ: enqueue chậm phía app;
  - phương án parity: dùng lịch TikTok như RE, phải xử lý locale/timezone.
  Chốt trước khi code.

## 5. Thứ tự thi công đề xuất

1. P0.1 dialog đa ngữ.
2. P0.2 xác nhận thành công + không false-complete.
3. P0.3 chống đăng trùng.
4. P1.1 editor selector.
5. P1.2 region.
6. P1.3 hashtag log.
7. P1.4 tự update yt-dlp/cloudflared (chọn A hay B trước).
8. P2 dọn dẹp/docs.

Sau mỗi mục: chạy

```powershell
.\.venv\Scripts\python.exe -m compileall -q mmo_app
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## 6. Điểm cần chốt trước khi thi công

- P0.2: khi không xác nhận được kết quả, chọn `ManualAction` (an toàn, có thể
  dừng job oan) hay retry tự động (nguy cơ đăng trùng)?
- P0.3: so bao nhiêu post gần nhất, trong bao nhiêu ngày?
- P1.2: region đặt ở tài khoản (đề xuất, vì GPM profile 1:1 tài khoản) hay
  bảng riêng; fail-open hay fail-closed khi dịch vụ IP lỗi?
- Có cần đặt lịch native TikTok không, hay chỉ enqueue chậm phía app?
- P1.4: chọn phương án A (binary `yt-dlp.exe` + auto-update) hay B (giữ
  module, update theo build)? Auto-update mặc định bật hay tắt?
- Có chuyển WebSub sang cloudflared quick tunnel không? Nếu có, cloudflared
  cũng vào phạm vi P1.4.

## 7. Không làm

- Không tự đổi proxy/VPN của GPM profile.
- Không copy binary/asset của tool RE.
- Không bỏ GPM để quay lại chế độ CDP thủ công.
- Không thêm RSS fallback.
