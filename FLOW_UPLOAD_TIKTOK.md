# Flow upload TikTok (hiện tại)

Tài liệu ngắn mô tả luồng upload thực tế trong `mmo_app/services.py`
(`UploadHandler`). Upload luôn qua GPM profile; không có chế độ CDP thủ công.

## 1. Điều kiện đầu vào

Một `upload_tasks` cần có:

- `path`: file video đã render.
- `caption`: caption đầy đủ (title + `({part})` nếu nhiều phần, nội dung
  caption/AI và hashtag). Không còn chỉ hashtag.
- `account.gpm_profile_id`: Profile ID trong GPM Login.
- `account.region` (tùy chọn): mã ISO-2 để kiểm tra exit IP.

`is_test=1` không bao giờ được đăng; task test dừng ở `test_ready`.

## 2. Mở GPM profile

- API mặc định `http://127.0.0.1:9495/api/v1`, timeout 60 giây.
- GPM trả CDP endpoint; app chờ `/json/version` sẵn sàng tối đa 60 giây.
- Nếu profile đang mở: dò CDP đang chạy, hoặc stop rồi start lại khi bật
  `gpm_reclaim_profile_in_use`.
- Lỗi mở profile: `ManualAction`.

## 3. Kết nối Playwright

- `playwright.chromium.connect_over_cdp(cdp_url)`, retry 1 giây/lần, tối đa
  60 giây.
- Dùng browser context đầu tiên.
- CDP dạng `ws://` được đổi sang HTTP endpoint khi có thể để tránh lỗi
  transfer file lớn.

## 3b. Warm-up extension

Trước khi mở bất kỳ trang TikTok nào (kể cả guard region), app mở một tab
trống và chờ `TIKTOK_PROFILE_WARMUP_MS` (10 giây) rồi đóng tab. Mục đích: GPM
báo CDP xong trước khi Chrome nạp xong extension của profile; Proton VPN cần
nạp/auto-connect trước, nếu không TikTok nhận exit IP gốc.

## 4. Guard region

Chỉ chạy khi `account.region` không trống:

1. Mở tab phụ, đọc JSON từ `https://ipwho.is/`
   (`country_code`), fallback `https://api.country.is/` (`country`).
2. Đóng tab.
3. Khớp region: tiếp tục upload.
4. Lệch region hoặc không xác định được IP: `ManualAction` (fail-closed).

Không tự đổi proxy/locale; cấu hình đó nằm trong GPM Login.

## 5. Chống đăng trùng

Chạy trước mỗi lần thử upload của job tự động (không áp cho upload thủ công):

1. Mở `https://www.tiktok.com/tiktokstudio/content`.
2. Đọc tối đa 10 post gần nhất (`[data-e2e="post-item"]`, fallback đọc body).
3. So khóa caption: dòng đầu, gồm title + `({part})`.
4. Khớp: coi như đã đăng, không upload lại; job cập nhật `completed`.
5. Không đọc được danh sách: log cảnh báo và upload bình thường.
6. Caption fixed nhiều dòng chỉ có `({part})` ở cuối bị bỏ qua kiểm tra để
   tránh false positive.

## 6. Mở trang upload và chọn file

- URL: `https://www.tiktok.com/tiktokstudio/upload?from=creator_center&tab=video`.
- Ưu tiên `input[type="file"]` (kể cả hidden), fallback nút
  `[data-e2e="select_video_button"]` / file chooser.
- File có đường dẫn tuyệt đối nhưng không tồn tại: lỗi ngay.

## 7. Nhập caption/hashtag

- Editor ưu tiên `.public-DraftEditor-content`, sau đó các selector
  `[contenteditable="true"]`/`textarea` như cũ.
- Caption được gõ đầy đủ; hashtag gõ theo regex `#[^\s#]+`.
- Mỗi hashtag chờ popup gợi ý và click item đầu tiên.
- Không thấy popup: thử Enter nhưng log đúng là "không thấy popup gợi ý",
  không báo đã chọn.

## 8. Bấm Post

- Nút: `button[data-e2e="post_video_button"]` trước, text/role chỉ fallback.
- Chờ video xử lý xong (`CheckCircleFill` hoặc nút Post sẵn sàng).
- Click Post bằng human click.

## 9. Xác nhận đăng

Sau khi bấm Post, app poll mỗi 500 ms tới timeout 150 giây:

1. Kiểm tra page crash/OOM trước mỗi vòng.
2. Gọi handler dialog xác nhận mỗi vòng:
   - regex đa ngữ (EN/VI/ES/PT/FR/DE/IT/ID/MS/NL/PL/TR/FIL/JA/ZH/KO);
   - fallback cấu trúc: `div.TUXModal[role="dialog"]` đang hiện thì bấm
     `button.TUXButton--primary`.
3. Nếu vẫn ở `/upload` sau 5 giây và nút Post sẵn sàng: bấm lại đúng một lần.
4. Đã rời `/upload`:
   - toast/alert/modal báo thành công (đa ngữ), hoặc
   - caption xuất hiện trong `tiktokstudio/content`, thì coi là thành công.
5. `about:blank` hoặc page crash không bao giờ là thành công.
6. Hết thời gian: `ManualAction`, không auto-retry để tránh đăng trùng.

Khi thành công, app cập nhật:

- `upload_tasks.status = completed`, `posted_at = utc_now()`
- `tiktok_accounts.posts_today += 1`, `status = idle`
- `media_items.status = uploaded`

## 10. Chẩn đoán lỗi

`_diagnose_tiktok_upload_page` ưu tiên cấu trúc:

- Login: `[data-e2e*="login"]`, `[data-e2e="login-modal"]`, URL `/login`.
- Captcha: `iframe[src*="captcha"]`, `[data-e2e*="captcha"]`,
  `[id*="captcha"]`.
- Lỗi trang: `[data-e2e*="error"]`.
- Sau đó mới dùng text làm fallback và trả thông báo `ManualAction`.

## 11. Timeout chính

| Bước | Timeout |
| --- | ---: |
| GPM API / chờ CDP | 60 giây |
| Kết nối Playwright CDP | 60 giây |
| Chọn file | 45 giây |
| Chờ editor caption | 150 giây |
| Chờ video xử lý + nút Post | 150 giây |
| Chờ xác nhận đăng | 150 giây (poll 500 ms) |
| Đọc region | 15 giây/dịch vụ |
| Kiểm tra lại danh sách post khi poll | 10 giây/lần |
