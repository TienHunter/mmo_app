# Flow upload TikTok (hiện tại)

Tài liệu ngắn mô tả luồng upload thực tế trong `mmo_app/services.py`
(`UploadHandler`). Upload luôn qua GPM profile; không có chế độ CDP thủ công.

## 1. Điều kiện đầu vào

Một `upload_tasks` cần có:

- `path`: file video đã render.
- `caption`: caption đầy đủ (title + `({part})` nếu nhiều phần, nội dung
  caption/AI và hashtag). Tài khoản bật `caption_hashtags_only` thì chỉ có
  hashtag: AI dùng hashtag AI sinh, nguồn cố định dùng ô Hashtag caption; không
  có title và không có part marker.
- `account.gpm_profile_id`: Profile ID trong GPM Login.
- `account.region` (tùy chọn): mã ISO-2 để kiểm tra exit IP.

`is_test=1` không bao giờ được đăng; task test dừng ở `test_ready`.

## 2. Mở GPM profile

- Prewarm chạy sau khi download xong và tài khoản đăng đã chốt
  (`DownloadHandler._finish_download`): thread nền mở profile, kiểm tra IP và
  mở sẵn tab `tiktokstudio` trong lúc video được xử lý. Discover không mở
  profile.
- API mặc định `http://127.0.0.1:9495/api/v1`, timeout 60 giây.
- GPM trả CDP endpoint; app chờ `/json/version` sẵn sàng tối đa 60 giây.
- Nếu profile đang mở: dò CDP đang chạy, hoặc stop rồi start lại khi bật
  `gpm_reclaim_profile_in_use`.
- Lỗi mở profile: `ManualAction`. Lỗi prewarm chỉ ghi WARNING và đóng profile;
  job upload vẫn tự mở lại.

## 3. Kết nối Playwright

- `playwright.chromium.connect_over_cdp(cdp_url)`, retry 1 giây/lần, tối đa
  60 giây.
- Dùng browser context đầu tiên.
- CDP dạng `ws://` được đổi sang HTTP endpoint khi có thể để tránh lỗi
  transfer file lớn.

## 3b. Chờ extension Proton VPN

Extension tự start cùng profile; không mở tab trống. Sau khi kết nối CDP, app
chờ lần lượt `10 → 20 → 30 → 30 → 30` giây, sau mỗi lần đọc exit IP qua
`ipwho.is`/`api.country.is`. Khớp region tài khoản (hoặc tài khoản không đặt
region và đọc được IP) thì mới mở trang upload. Hết 5 lần vẫn sai/không đọc
được IP: dừng job `manual_action` và đóng profile (`TikTokVpnNotReady`).
Prewarm kiểm tra IP cùng cách rồi mở sẵn `https://www.tiktok.com/tiktokstudio`
và chờ `document.readyState == "complete"` (tối đa 180 giây); upload dùng lại
tab đó. Sau `goto` trang upload (timeout 180 giây), app chờ
`document.readyState == "complete"` và nút chọn video
(`data-e2e="select_video_button"`) visible + enabled (`aria-disabled=false`,
`data-loading=false`) rồi mới tìm input file.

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

1. Mở `https://www.tiktok.com/tiktokstudio`.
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

## 6b. Dùng lại tab giữa các phần

Sau khi đăng thành công, app chờ tối đa 15 giây tab tự redirect về
`https://www.tiktok.com/tiktokstudio/content` rồi giữ nguyên tab đó. Phần/video
tiếp theo của cùng profile bấm nút upload trên chính tab đó (chỉ chờ
`document.readyState == "complete"` chứ không `goto` lại trang nội dung).
Prewarm mở sẵn tab này trước khi xử lý xong nên upload không phải chờ tải
trang. Không thấy redirect trong 15 giây hoặc tab crash thì đóng tab. Tab
chỉ bị đóng khi upload lỗi/OOM, khi hết 15 giây chờ redirect, hoặc khi
profile bị đóng lúc tài khoản hết phần chờ; lần WebSub sau mở profile và tab mới.

## 6c. Không retry, lỗi dừng cả video

Mỗi upload chỉ chạy một lượt: lỗi OOM/crash, selector, timeout, region... đều
ghi ERROR kèm bước lỗi rồi dừng job ngay (không reload tab, không `retry_wait`,
không phụ thuộc `failed_job_policy`). Job lỗi thành `failed`.

Khi một phần lỗi, app hủy toàn bộ phần còn lại của cùng video: các job upload
của video đó (trừ job đang lỗi) thành `cancelled`, mọi task `pending` của video
thành `cancelled` (**Đã hủy đăng**), ghi WARNING vào từng job. Video/kênh khác
vẫn được claim và đăng bình thường. Muốn đăng lại video đã hủy thì bấm
**Thử lại đăng** ở Hàng đợi hoặc dashboard.

## 7. Nhập caption/hashtag

- Caption nhập ngay sau khi chọn file để chạy song song lúc video đang tải
  lên. Editor TikTok re-render theo tiến độ upload và có thể làm rơi đoạn cuối
  vừa nhập (lỗi từng gặp: thiếu hashtag cuối caption). Không nhập lại: lệch
  thì chỉ log WARNING rồi vẫn đăng.
- Editor ưu tiên `.public-DraftEditor-content`, sau đó các selector
  `[contenteditable="true"]`/`textarea` như cũ.
- Caption nhập theo từng đoạn chữ/hashtag bằng `keyboard.insert_text` (một
  input event/đoạn), `Enter` giữa các dòng. Sau mỗi đoạn, đọc lại `inner_text`
  và chờ Draft.js commit xong (tối đa 2 giây) mới nhập đoạn kế tiếp.
- Mỗi hashtag nhập nguyên cụm, chờ chữ commit, rồi click option có text khớp
  đúng hashtag (casefold); không lấy option đầu tiên/option khác. Sau đó chờ
  Draft.js commit và bấm `Escape` đóng popup.
- Không thấy option khớp: gõ thêm một ký tự `s` vào cuối hashtag để TikTok
  xổ lại popup rồi tìm option khớp đúng hashtag lần nữa (chèn cả cụm bằng
  một `insert_text` thường không mở popup). Click được thì suggestion thay
  lại text, giữ nguyên hashtag gốc; vẫn không khớp thì để nguyên text (kèm
  `s`) và log WARNING. Không Backspace/retype hashtag: thao tác đó chạy đua
  với state Draft.js và làm rơi chữ (lỗi từng gặp: mất cả đoạn caption hoặc
  chỉ còn hashtag cuối).
- Sau khi nhập, đọc lại `inner_text`, so khớp với caption dự định; lệch thì
  đọc lại trong 3 giây (`TIKTOK_CAPTION_VERIFY_SECONDS`); vẫn lệch thì log
  WARNING "caption sau khi nhập không khớp nội dung cần đăng; cần ..., hiện
  tại ... Vẫn đăng video." và vẫn bấm Post, không chặn job (video đã tải lên
  xong).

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
3. Không bao giờ bấm Post lần thứ hai trong cùng lượt.
4. Đã rời `/upload`: toast/alert/modal báo thành công (đa ngữ) hoặc caption
   xuất hiện trong `tiktokstudio` thì xác nhận sớm.
5. Quy tắc chốt: **đã bấm Post = coi như đăng thành công**. Hết 150 giây chưa
   xác nhận, hoặc tab crash/OOM sau khi bấm Post, app chỉ ghi WARNING
   "coi như đã đăng theo quy tắc đã bấm Post" rồi chốt `completed`, không
   upload lại. Crash/`about:blank` trước khi bấm Post vẫn là lỗi.
6. Job chạy lại thấy task `posting` cũng chốt luôn `completed` (không đăng lại);
   muốn đăng lại thật phải **Thu hồi đã đăng** rồi Thử lại.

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
