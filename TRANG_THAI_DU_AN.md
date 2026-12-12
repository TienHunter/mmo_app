# Trạng thái dự án — bàn giao cho phiên chat mới

Cập nhật: 2026-12-07

Đọc file này trước khi sửa code. Nó ghi trạng thái thực tế, các quyết định đã
chốt, chỗ đang dở và cách kiểm tra. Tài liệu liên quan:

- `CLAUDE.md` — hướng dẫn ngắn tự nạp mỗi phiên; trỏ về file này.
- `SPEC_VIDEO_PROCESSING_RULES.md` — spec xử lý video/caption.
- `NOTES_CAPTION_COMPOSE.md` — caption + AI.
- `NOTES_SELECTOR_LOCALIZATION.md` — selector TikTok còn bám text.

## 1. Project là gì

MMO App: desktop Windows một tiến trình, tự động hóa:

```text
Theo dõi kênh YouTube → tải video mới → xử lý/cắt video → đăng TikTok
```

UI PySide6 mới trong `mmo_app/ui/`; core nằm ở `Application`, `services.py`,
`database.py`, `settings.py`. UI Tkinter cũ `mmo_app/desktop.py` không còn là
entry point.

## 2. Môi trường, chạy, test

- Python 3.12, PySide6-Essentials, SQLite WAL.
- Entry point: `main.py` → `mmo_app/ui/main_window.py`.
- Chỉ dùng `.venv` trong `D:\mmo\mmo_app`.

```powershell
cd D:\mmo\mmo_app
.\.venv\Scripts\python.exe main.py
```

```powershell
cd D:\mmo\mmo_app
.\.venv\Scripts\python.exe -m compileall -q mmo_app
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Trạng thái test lúc bàn giao: **179 tests OK** (2026-12-03).

Dữ liệu runtime trên máy này:

- DB: `%LOCALAPPDATA%\MMOApp\mmo_app.db`
- Settings: `%LOCALAPPDATA%\MMOApp\settings.json`
- Log file: `%LOCALAPPDATA%\MMOApp\logs\mmo_app.log`
- Binary tự cập nhật: `%LOCALAPPDATA%\MMOApp\bin\yt-dlp.exe`,
  `cloudflared.exe`, metadata `binaries.json`.

Snapshot cấu hình đang dùng (có thể đã đổi sau này):

- `video_speed = 1.3`, `video_zoom_percent = 120` (giá trị fallback global).
- `video_encoder = cuda`; `download_quality = best`.
- AI: `ai_api_url = https://api.deepseek.com/chat/completions`,
  `ai_model = deepseek-chat`; API key chưa điền.
- Tài khoản TikTok `tiktok_test_1` / `tiktok_test_2`: speed `1.15`,
  zoom `100×140`, overlay bật, output `D:/video_mmo/mexico_test_*`.
- Kênh YouTube đang route: `Todo Pintado` (`UC4qF34Di2QIQ_oouiF88_4g`).

## 3. Luồng hoạt động

```text
WebSub push hoặc thông báo YouTube trên Windows phát hiện video (cái nào trước dùng cái đó)
  → YouTubeService.discover: lọc giờ/thứ, chọn tài khoản nhận video (đọc metadata
    nếu kênh lọc dài/Short), kêu chuông, tạo job download
  → media_items + job download
  → DownloadHandler: tải file, chốt tài khoản đăng, enqueue process + mở trước
    GPM profile và tải sẵn TikTok Studio
  → ProcessHandler: cắt/render từng phần; phần nào xong tạo artifact +
    upload_task + job upload cho phần đó ngay, không chờ các phần còn lại
  → UploadHandler: dùng profile/tab đã mở sẵn, Playwright đăng TikTok
```

- **Fast path thông báo Windows** (`youtube_notifications.py`): thread
  `youtube-notifications` đọc read-only `%LOCALAPPDATA%\Microsoft\Windows\
  Notifications\wpndatabase.db` mỗi 3 giây, lấy toast có `youtube.com`, parse
  `<text>` (tên kênh + tiêu đề) và `launch` (`#1<video_id|channel_id>`).
  Chỉ xử lý kênh đang theo dõi (`channels.active=1`); video-id thì resolve
  tiêu đề đầy đủ qua yt-dlp, channel-id thì tìm video khớp tiêu đề (so khớp
  tiền tố vì toast bị cắt) trên trang kênh. Sau đó gọi chung
  `YouTubeService.discover` nên trùng với WebSub tự bỏ qua. Bỏ qua toast
  live/premiere đang phát. Watermark FILETIME chỉ giữ trong RAM: app Bắt đầu
  thì bỏ qua thông báo cũ trong Action Center. Tắt được ở Cài đặt → Theo dõi
  YouTube; không có toast thì WebSub vẫn là nguồn chính.

- **Upload TikTok** (`UploadHandler`):
  - Prewarm chỉ chạy sau khi tải xong và `media_items.upload_account_id` đã
    chốt (`DownloadHandler._finish_download`), không chạy ở discover. Thread
    nền `UploadHandler.prewarm_for_account` mở GPM profile, chờ VPN/kiểm tra
    exit IP rồi mở sẵn tab `tiktokstudio` (`_preload_tiktok_studio`) trong
    lúc video được cắt/render. Mỗi profile chỉ mở trước một lần cho tới khi
    đóng; lỗi prewarm ghi WARNING và đóng profile, job upload vẫn tự mở lại.
  - Không mở tab trống. Khi mở profile (prewarm và upload), sau khi kết nối
    CDP app chờ VPN theo bậc `10 → 20 → 30 → 30 → 30` giây
    (`TIKTOK_VPN_WAIT_STEPS`); sau mỗi lần chờ đọc exit IP bằng tab
    `ipwho.is`/`api.country.is`. Đọc được IP và khớp `region` tài khoản
    (hoặc tài khoản không đặt region) thì mới mở trang. Hết 5 lần vẫn không
    đọc được IP hoặc sai region thì ném `TikTokVpnNotReady`
    (close_profile), job dừng `manual_action` và profile do app mở bị đóng
    ngay (kể cả còn job chờ khác của tài khoản). Kết quả kiểm tra exit IP được
    nhớ theo profile trong 300 giây (`TIKTOK_REGION_VERIFY_TTL_SECONDS`); các
    phần tiếp theo của cùng phiên profile bỏ qua chờ VPN. Cache bị xóa khi mở
    profile mới hoặc đóng profile.
  - Prewarm mở sẵn `https://www.tiktok.com/tiktokstudio` và chờ
    `document.readyState == "complete"` (tối đa 180 giây). Lúc upload, app
    dùng lại chính tab đó, không `goto` lại trang nội dung, rồi bấm nút
    upload `button[data-tt="Sidebar_UploadEntrance_WideButton"]` hoặc bản
    icon-only `button[data-tt="Sidebar_UploadEntrance_Button"]` khi sidebar
    thu gọn/màn hình nhỏ (fallback `data-e2e="upload-button"` và text
    Cargar/Tải lên/Đăng tải/Upload) để TikTok chuyển sang trang upload.
    Không goto thẳng URL upload.
  - Sau khi bấm nút upload và trang upload tải xong (`document.readyState ==
    "complete"`, timeout 180 giây), app chờ **nút chọn video** sẵn sàng
    (`button[data-e2e="select_video_button"]` hoặc aria-label Select/
    Seleccionar/Chọn video, kiểm tra visible + `aria-disabled`,
    `data-disabled`, `data-loading`); thấy nút (hoặc input file) rồi mới bắt
    đầu tìm input file. Hết 180 giây chưa xong thì lỗi có ghi bước và số giây.
  - Không còn kiểm tra đăng trùng trước upload dựa vào caption. Task đã
    `completed`/`posting` tự bị bỏ qua theo `upload_tasks`; caption giống nhau
    giữa các phần (nhất là chế độ chỉ hashtag) không còn làm mất upload.
  - Dialog xác nhận đăng được nhận theo regex đa ngữ và fallback cấu trúc
    `div.TUXModal[role="dialog"]` + `button.TUXButton--primary`; handler chạy
    trong vòng poll. Không bao giờ bấm Post lần hai trong cùng lượt.
  - Chống đăng trùng: ngay trước khi bấm Post, `upload_tasks.status` được ghi
    `posting` (UI hiển thị **Đã bấm đăng (chờ xác nhận)**). Quy tắc hiện tại:
    **đã bấm Post = coi như đăng thành công**. Job chạy lại thấy `posting` thì
    chốt luôn `completed` + `posted_at`, cập nhật `media_items=uploaded` và
    counter, không upload lại. OOM/crash sau khi bấm Post cũng chốt thành công.
    Khi pipeline Bắt đầu, `finish_posting_tasks()` chốt mọi task `posting` còn
    sót từ lần chạy trước. Muốn đăng lại thật thì **Thu hồi đã đăng** trong
    Hàng đợi (về `pending`) rồi Thử lại.
  - Không kiểm tra kết quả sau Post: bỏ đọc toast/modal và so caption trên
    trang nội dung, xóa `_recent_post_matches_caption` và
    `_has_tiktok_publish_success_text`. Sau khi bấm Post chỉ chờ tối đa 15
    giây bấm hộp thoại xác nhận đăng lần hai nếu có rồi chốt `completed`
    theo quy tắc đã bấm Post.
  - Đăng thành công thì chờ tối đa 15 giây tab tự redirect về
    `tiktokstudio/content` rồi giữ tab; phần/video tiếp theo của cùng profile
    bấm nút upload ngay trên tab đó, không `goto` lại trang nội dung. Tab chỉ
    bị đóng khi upload lỗi/OOM, khi hết 15 giây mà URL vẫn chưa phải content,
    hoặc khi profile bị đóng lúc hết phần chờ.
  - Sau khi đăng xong task cuối của tài khoản (không còn job upload
    queued/leased/retry_wait, không còn job tải/xử lý của kênh route về tài
    khoản), app gọi GPM `GET /api/v3/profiles/close/{id}`. Build GPM 129+
    trả success cho `/profiles/stop/{id}` nhưng **không đóng browser**; client
    thử `close` trước, chỉ fallback `stop` khi build cũ không có route close. Mọi job tải/xử lý/đăng kết thúc ở
    trạng thái lỗi, `manual_action`, bị Kill job hoặc video bị bỏ qua bởi bộ
    lọc dài/Short/hướng cũng kiểm tra và đóng profile rỗi ngay. Bấm **Tạm
    dừng** hoặc **Kill job** cũng đóng mọi profile do app đã mở (Kill job chạy
    việc đóng ở thread nền để không chặn UI). Khi app dừng hẳn (pipeline đã
    join xong) cũng đóng mọi profile do app mở. Chỉ đóng profile do app đã mở;
    lỗi đóng chỉ ghi WARNING.
  - Mọi bước upload ghi INFO/WARNING vào `job_events`; lỗi thoát khỏi upload
    (kể cả timeout chờ video xong/nút Post, timeout chọn file, timeout CDP)
    đều ghi ERROR với thông điệp nêu bước và số giây chờ, không chỉ hiện toast.
    Riêng lần mở trang `tiktokstudio/upload` đầu tiên có thể chậm vì VPN, đặt
    timeout load trang **180 giây** (`TIKTOK_PAGE_LOAD_TIMEOUT_MS`).
  - Ô caption ưu tiên `.public-DraftEditor-content`; caption nhập ngay sau
    khi chọn file, song song lúc video tải lên. Caption nhập theo từng đoạn
    chữ/hashtag bằng `keyboard.insert_text`, `Enter` giữa các dòng. Sau mỗi
    đoạn, app đọc lại `inner_text` và chờ Draft.js commit xong mới nhập đoạn
    kế tiếp. Với hashtag, chỉ click option có text **khớp đúng hashtag** (so
    casefold) sau khi chữ đã commit; không click option đầu tiên/option khác.
    Không thấy option khớp thì giữ nguyên text hashtag đã nhập và log
    WARNING; không gõ thêm ký tự vào cuối hashtag. Không Backspace/retype
    hashtag: thao tác đó tranh chấp state Draft.js và làm mất chữ. Sau mỗi
    hashtag bấm `Escape` đóng popup.
  - Editor re-render theo tiến độ upload và có thể làm rơi chữ vừa nhập.
    Không nhập lại: cuối bước nhập app so `inner_text` với caption dự định;
    lệch thì ghi WARNING (cần ..., hiện tại ...) rồi vẫn bấm Post: video đã
    tải lên xong, không để lỗi caption chặn job.
  - Đặt file vào `input[type=file]` qua **CDP `DOM.setFileInputFiles`**
    (`Runtime.evaluate` tìm input → `DOM.describeNode` lấy `backendNodeId`),
    giống cách AutomationTool (Rust) làm; chỉ fallback Playwright
    `set_input_files` nếu CDP lỗi. Lý do: Playwright hay timeout 30 giây trên
    input ẩn của TikTok Studio dù đã resolve được phần tử.
  - **Không thử lại trên trang TikTok**: mỗi upload chỉ chạy đúng một lượt
    (OOM/crash không reload tab thử lần 2). Lỗi được log ERROR kèm bước lỗi,
    đóng tab, job đó `failed` ngay (không `retry_wait`, bỏ qua
    `failed_job_policy`).
  - Khi một phần lỗi, `stop_video_uploads()` hủy **toàn bộ phần còn lại của
    cùng video**: job upload của video đó (trừ job đang lỗi) thành `cancelled`,
    mọi task `pending` của video thành `cancelled` (**Đã hủy đăng**), ghi
    WARNING vào từng job. Hết video đó thì pipeline tiếp tục claim job upload
    của video khác/kênh khác bình thường. Muốn đăng lại cả video phải bấm
    **Thử lại đăng**. Log 2026-12-03: file 48.9MB chết ngay khi
    `set_input_files`; nay app ghi lỗi rồi dừng, không mở lại tab.

- **Download** (`DownloadHandler`): nếu có `bin/yt-dlp.exe` (bản updater tải)
  hoặc `tools/yt-dlp/yt-dlp.exe` thì chạy binary qua `run_tracked` (Kill job
  ngắt được), fallback `import yt_dlp`. Binary dùng `--js-runtimes` như cũ.
  - Lọc theo kênh `channel_route_sources.video_type`: `all` / `long` /
    `short`. Short = video dọc/vuông tối đa **180 giây**; metadata thiếu
    duration thì tải tiếp (fail-open). Video không khớp bị đánh
    `media_items.status='skipped'`, ghi event, không tạo job process.
- **Tự cập nhật binary** (`updater.py`, mặc định tắt): mỗi binary có mode riêng
  `off` / `check` / `auto` (`ytdlp_update_mode`, `cloudflared_update_mode`).
  `auto` tải/cài; `check` dùng `available_version()` rồi hiện nút **Cập nhật**
  riêng ở status bar, không tự cài. Mỗi dòng trong Cài đặt có nút **Kiểm tra**
  dùng `version_info()` để so version đã cài với latest và hiện **Cập nhật
  ngay** nếu lệch. Kiểm tra GitHub release tối đa 1 lần/ngày; chỉ repo
  `yt-dlp/yt-dlp` và `cloudflare/cloudflared`; tải `.tmp`, verify SHA-256
  (SHA2-256SUMS hoặc digest GitHub), chạy `--version`, rồi `os.replace`; lỗi
  giữ bản cũ. Riêng cloudflared khi chưa có binary (quick tunnel) tải thẳng
  `releases/latest/download` và verify chữ ký Authenticode Cloudflare. Không
  thay binary khi có job `leased`; auto update không thay cloudflared khi
  tunnel đang chạy, còn nút Cập nhật thủ công sẽ dừng/khởi động lại tunnel.

Job nằm trong bảng `jobs`, trạng thái `queued/leased/retry_wait/completed/
failed/manual_action/cancelled`. `PipelineOrchestrator` claim job theo loại.

- **Kill job** (nút ở Tổng quan, có popup xác nhận): job đang `leased` →
  `manual_action` với message "Đã dừng bởi Kill job; bấm Thử lại để chạy lại"
  nên hiện ở **Cần xử lý**; ghi `job_events` WARNING cho từng job và một dòng
  hệ thống `Kill job: đã dừng X job, dừng Y tiến trình đang chạy` (hiện ở Nhật
  ký/Hoạt động); sau đó kill tiến trình con đang chạy (`run_tracked`
  bọc Popen; hiện áp cho 3 lệnh ffmpeg encode của ProcessHandler). Worker nhận
  `JobKilled`, không ghi đè trạng thái; `complete()/fail()/manual_action()` chỉ
  đổi job đang `leased`. Giới hạn: download yt-dlp bản module Python và upload
  Playwright chạy trong tiến trình app nên chỉ được đánh dấu dừng, không ngắt
  ngay; bản binary `bin/yt-dlp.exe` thì Kill job ngắt được.

## 4. Schema / migration

`SCHEMA_VERSION = 20`, migration tự chạy trong `Database.migrate()`.
Migration 18 bật `publish_enabled=1` cho toàn bộ tài khoản hiện có một lần
(qua giai đoạn test); tài khoản tạo mới mặc định **Cho phép app bấm Đăng** =
bật, người dùng vẫn tắt lại được và lần migrate sau không ghi đè.
Migration 19 đặt `delete_rendered_after_upload=0` một lần cho tài khoản hiện
có (mặc định tắt).
Migration 20 không đổi dữ liệu: chỉ thêm cột `download_quality` mặc định `''`
(tài khoản cũ theo Cài đặt chung).

Các cột quan trọng:

- `tiktok_accounts`:
  - cấu hình xử lý: `speed`, `zoom_width_percent`, `zoom_height_percent`,
    `trim_start_seconds`, `trim_end_seconds`, `split_enabled`, `overlay_enabled`,
    `background_path` (dialog tài khoản chỉ còn `''` = nền đen, `blur` = nền
    mờ; giá trị đường dẫn cũ vẫn được pipeline dùng nếu chưa sửa tài khoản),
    `output_dir`, `notification_sound`, `bell_enabled`
    (mặc định 1; tắt thì tài khoản không kêu chuông khi nhận video mới),
    `delete_source_after_cut` / `delete_rendered_after_upload`
    (`delete_source_after_cut` mặc định 1: xóa file video gốc sau khi cắt
    xong; `delete_rendered_after_upload` mặc định 0: không tự xóa file đã cắt
    sau khi đăng, người dùng tích mới bật),
    `download_quality` (`''` = theo Cài đặt chung; preset giống Cài đặt,
    áp dụng khi tải video cho đúng tài khoản nhận video)
  - caption: `caption_mode` (`''` = theo global, `fixed`, `ai`), `caption_text`
    (legacy), `hashtags`, `caption_hashtags_only` (1 = chỉ nhập hashtag lên mô
    tả TikTok, bỏ title/part; nguồn AI lấy hashtag AI sinh, còn lại lấy
    `hashtags`)
  - đăng bài: `publish_enabled`, `one_source_per_day`, `daily_limit`,
    `posts_today`, `counter_date`,
    `active`, `gpm_profile_id`, `region` (ISO-2, `''` = bỏ qua guard region)
  - `tiktok_url`: link kênh TikTok, chỉ dùng trong tin nhắn Telegram
    (`Thông báo đã đăng` / `Thông báo kiểm tra`); trống thì tin chỉ có tên kênh
  - AI riêng: `ai_api_url`, `ai_api_key`, `ai_model`, `ai_system_prompt` (legacy,
    fallback khi Settings trống; prompt theo thị trường đọc từ
    `Settings.ai_system_prompts` theo `region`)
- `media_items`: `caption` lưu caption gốc sinh ra ở bước process (AI/fixed,
  kể cả tài khoản đang tắt nên không có `upload_tasks`).
  `upload_account_id` là tài khoản thắng video khi một kênh có nhiều tài khoản
  cùng theo dõi (NULL = row cũ, fallback tài khoản route đầu tiên).
- `upload_tasks`: `is_test`, `status` (`pending`, `test_ready`, `posting`,
  `completed`, `cancelled`), `caption`,
  `scheduled_at`, `posted_at`, `created_at` (UTC; row cũ NULL thì UI fallback
  `media_items.updated_at`). `posting` = đã bấm Post lần đầu, chưa xác nhận.
- `telegram_outbox`: hàng đợi gửi Telegram. Mỗi video nguồn + tài khoản sinh
  2 dòng `kind='posted'` (gửi ngay) và `kind='remind'` (hẹn sau 135 phút),
  thêm tối đa 1 dòng `kind='retry'` cho các lần thử lại đăng (cập nhật và
  gửi lại mỗi lần có phần mới đăng); `UNIQUE(media_item_id,account_id,kind)`
  chống trùng; `sent_at` NULL =
  chưa gửi, lỗi ghi `attempts`/`error_message` và retry ở vòng quét sau.
- Trang **Hàng đợi & lịch đăng** hiển thị cả video đã render nhưng chưa có
  `upload_tasks` (tài khoản route đang tắt) với trạng thái **Chưa xếp lịch**,
  nên video nhận từ WebSub vẫn thấy trong queue; cột **Tạo lúc** theo UTC+7,
  cột **Đường dẫn** là file render. Cột **Caption** đã chuyển sang trang
  **Thư viện video** (đọc `media_items.caption`); trang này có thêm cột
  **Kênh TikTok** lấy tên tài khoản qua route của kênh YouTube.
- Đăng thủ công: chọn dòng trong bảng Hàng đợi rồi bấm
  **Đánh dấu đã đăng** → `upload_tasks.status='completed'`, điền `posted_at`,
  `media_items.status='uploaded'`. Dòng **Chưa xếp lịch** được tạo
  `upload_tasks` completed với account của route; dòng không có account hoặc
  task test bị bỏ qua. Job upload đã xếp lịch mà task đã completed sẽ tự bỏ
  qua, không đăng lại.
- **Thu hồi đã đăng**: chọn dòng đang Đã đăng rồi bấm nút → task có job upload
  trở về `pending` và xóa `posted_at`; job `upload:{id}` giữ nguyên, chỉ được
  xếp lại khi người dùng bấm **Thử lại đăng**. Task do Đánh dấu tạo ra (không
  có job `upload:{id}`) bị xóa để dòng trở lại **Chưa xếp lịch**.
  `media_items` về `processed` nếu không còn task completed nào khác của video đó.
- **Thử lại đăng**: nút ở Hàng đợi, áp cho dòng `pending` hoặc `cancelled` →
  task về `pending` và job upload được `queued` lại (tạo mới nếu thiếu). Dòng
  đang `leased` (đang đăng dở) hoặc `posting` bị bỏ qua để tránh đăng trùng.
- **Hủy đăng**: nút ở Hàng đợi, áp cho dòng `pending` → task `cancelled`, job
  upload `cancelled`. Task `cancelled` không được tự xếp lại; nếu job đang chạy
  dở, bước bấm Post kiểm tra lại status và dừng trước khi đăng.
- **Không tự chạy job chưa xong khi Bắt đầu**: `hold_unfinished_jobs()` đổi
  mọi job `download`/`process`/`upload` còn `queued`/`leased`/`retry_wait` ở
  thời điểm bấm Bắt đầu — bất kể xếp từ phiên nào, kể cả **Dùng link** trước
  đó — sang `manual_action`; job hiện ở mục **Cần bạn xử lý** (Tổng quan) với
  nút **Thử lại** / **Bỏ qua**. Job upload kèm nhắc **Thử lại đăng** trong
  Hàng đợi; task vẫn `pending` và không tự đăng. Job tạo ra sau khi pipeline
  đang chạy vẫn chạy tự động như cũ; job `completed`/`failed`/`cancelled` giữ
  nguyên. Video mới xử lý xong trong phiên đang chạy vẫn tạo job và đăng tự
  động như bình thường.
- `channel_route_sources`, `channel_routes`: route kênh YouTube → tài khoản.
  Một kênh YouTube có thể được nhiều tài khoản cùng theo dõi: mỗi tài khoản
  một dòng `channel_route_sources` (khóa chính `(route_id, channel_id)`),
  không còn ràng buộc `UNIQUE(channel_id)`. Trang **Kênh theo dõi** hiển thị
  mỗi kênh một dòng cho mỗi tài khoản; **Sửa**/**Xóa** chỉ tác động dòng của
  tài khoản đó, xóa dòng cuối cùng mới xóa kênh khỏi `channels`.
  `channel_route_sources.active` bật/tắt theo từng cặp kênh + tài khoản:
  **Tạm dừng** một dòng không ảnh hưởng dòng của tài khoản khác;
  `channels.active` tự suy ra = còn ít nhất một dòng `active=1` (kèm route
  active), nên WebSub chỉ dừng khi mọi tài khoản đều tạm dừng.
  `channel_route_sources.video_type` = `all` / `long` / `short` (lọc video tải
  về theo kênh). `follow_account = 1` (mặc định): kênh dùng tốc độ, zoom và
  bỏ đầu/cuối của tài khoản TikTok; `= 0`: dùng `speed`,
  `zoom_width_percent`, `zoom_height_percent`, `trim_start_seconds`,
  `trim_end_seconds` riêng của kênh. `skip_hours` là danh sách khung giờ
  (UTC+7) dạng `HH:MM-HH:MM`, cách nhau bằng dấu phẩy; video **nhận được**
  (WebSub/thông báo, tức `media_items.created_at`) lúc rơi vào khung bị bỏ qua
  vĩnh viễn, hỗ trợ khung qua nửa đêm (vd `22:00-06:00`). `post_weekdays` là
  danh sách thứ được nhận video, lưu số `0-6` (`0`=Thứ 2 … `6`=Chủ nhật),
  cách nhau bằng dấu phẩy; rỗng = nhận mọi ngày, video nhận ngoài các thứ đã
  chọn bị bỏ qua. Giờ/ngày lọc tính theo **lúc nhận video**, không dùng
  `published_at` của YouTube (cột này vẫn lưu để hiển thị).
  Migration chuyển kênh có speed riêng cũ
  (> 0) sang `follow_account=0` và chép zoom/trim hiện tại của tài khoản để
  giữ nguyên hành vi.
- Chia sẻ kênh cho nhiều tài khoản là độc quyền theo video: ngay ở
  `YouTubeService.discover`, duyệt route theo `channel_routes.id` tăng dần
  trong các dòng `channel_route_sources` đang `active=1`,
  tài khoản đầu tiên qua cả `skip_hours`, `post_weekdays` và `video_type` được
  ghi vào `media_items.upload_account_id`; chuông dùng đúng tài khoản đó;
  prewarm GPM chỉ chạy trong `_finish_download` sau khi tải xong. Kênh có lọc
  `video_type` thì discover đọc metadata yt-dlp
  (`--dump-single-json --skip-download`) để biết thời lượng; đọc lỗi thì để
  `_finish_download` chốt bù và kêu chuông/prewarm sau khi tải. Video chỉ render
  một lần theo cấu hình tài khoản thắng, caption/AI cũng theo tài khoản thắng,
  và chỉ tài khoản thắng có `upload_tasks`. Tài khoản thắng inactive vẫn tải
  và render theo cấu hình của nó nhưng không tạo upload task; tài khoản khác
  không nhận lại video đó. Discovery chỉ đánh `skipped` khi mọi tài khoản của
  kênh đều từ chối giờ/thứ hoặc `video_type`.

Cột nullable có ý nghĩa kế thừa (NULL = lấy global): `split_enabled`,
`overlay_enabled`, `publish_enabled`. `output_dir = ''` dùng thư mục chung.
`caption_text` và `ai_api_*` của tài khoản là legacy; caption/AI giờ cấu hình
chung ở `Settings`, cột tài khoản chỉ còn làm fallback.

## 5. Quy tắc xử lý video hiện tại

- Mỗi phần render xong được lưu artifact và tạo `upload_tasks` + job upload
  ngay, không đợi render đủ các phần; upload worker có thể đăng phần 1 trong
  lúc phần 2 đang cắt. Caption/số phần dùng `total_parts` tính trước vòng render.
- **1 video nguồn/ngày** (`tiktok_accounts.one_source_per_day=1`, chỉ khi
  tài khoản đang được phép đăng): video nhận tự động qua WebSub/thông báo chỉ
  tạo job upload cho video nguồn đầu tiên trong ngày; các video nguồn khác
  vẫn tải và cắt nhưng chỉ tạo `upload_tasks` trạng thái `pending`, không xếp
  job upload. Mốc ngày tính theo timezone của `region` tài khoản
  (`region_day_bounds`, thiếu `region` thì dùng UTC+7). Task `is_test`, lần
  chạy link thủ công và nút **Thử lại đăng** trong Hàng đợi luôn được xếp job
  bình thường.

- Đầu ra cố định 9:16, canvas 1080×1920. Nền video chọn trong dialog tài
  khoản, chỉ có 2 lựa chọn: **Nền đen** (`background_path=''`, `scale + pad`)
  hoặc **Nền mờ** (`background_path='blur'`: `split` video, nhánh nền scale
  phủ kín khung + `gblur` rồi overlay video gốc ở giữa). Nền mờ chạy CPU;
  riêng encoder `cuda*` dùng pipeline hybrid: NVDEC, `scale_cuda` nhánh nền
  xuống 1/8 canvas (134×240 với 9:16), `hwdownload` rồi crop + `gblur` trên
  khung nhỏ, `hwupload_cuda` rồi `scale_cuda` phóng lên canvas. Surface 1088
  của bước phóng được reset về 1080 bằng `hwdownload`/`hwupload_cuda` trước
  `overlay_cuda` video gốc/caption, encode NVENC. Hai `scale_cuda` trong nhánh
  nền tách nhau bằng chu kỳ `hwdownload`/`hwupload_cuda`; lỗi CUDA vẫn
  fallback CPU. Mặc định CPU `libx264 -crf 18 -pix_fmt yuv420p`.
- Bộ mã hóa chọn ở **Cài đặt → Hệ thống**: `auto` (dò CUDA/QSV/AMF rồi
  fallback CPU), `cuda` (CUDA CQ23), `cuda_cq27`, `cuda_cq27_max`
  (CQ27 + maxrate 2.5M/bufsize 5M), `cpu` (libx264), `intel` (h264_qsv),
  `amd` (h264_amf). Các mức `cuda*` dùng full pipeline GPU (kể cả nền mờ
  hybrid); lỗi thì tự chạy lại bằng CPU. Giá trị cũ `nvidia` được map sang
  `cuda`.
  Zoom >100 hoặc zoom rộng/cao lệch dùng GPU scale rồi hwdownload để crop/pad
  CPU, sau đó hwupload lại. Caption CUDA là nền trắng không bo góc (NV12);
  CPU giữ bo góc.
- Bỏ đầu/bỏ cuối (`trim_start_seconds`, `trim_end_seconds`, mặc định 0, sửa
  trong dialog tài khoản nhóm **Xử lý video**, hoặc riêng cho kênh trong
  dialog Sửa kênh khi bỏ tích **Theo tài khoản TikTok**): cắt bỏ đúng số giây
  đầu/cuối của video gốc trước khi áp speed. Split tính trên thời lượng còn
  lại **sau trim và sau speed**; các phần render bắt đầu tại
  `trim_start + offset`. Nếu tổng trim vượt thời lượng video thì bỏ qua trim
  và ghi WARNING.
- Speed/zoom/trim lấy từ tài khoản TikTok khi
  `channel_route_sources.follow_account=1` (mặc định); khi `= 0` lấy giá trị
  riêng của kênh (`speed` > 0, nếu 0 thì fallback về speed tài khoản). Video
  dùng link luôn dùng cấu hình tài khoản.
- Speed áp dụng trước, chia phần theo thời lượng **sau speed**. Bốn mốc chỉnh
  ở **Cài đặt → Cắt video tự động** (`split_threshold_seconds`, mặc định
  300/480/900/1080 giây; nút **Mặc định** trả 4 mốc về giá trị này):
  - `<5 phút`: 1 phần
  - `5–8`: 2, `8–15`: 3, `15–18`: 4, `≥18`: 5
- Tối đa 5 phần. Các phần không bằng hệt nhau: offset `-3%, +5%, +4%, -2%`,
  phần đầu luôn ngắn hơn độ dài trung bình để xử lý xong sớm nhất; phần cuối
  hấp thụ dư, luôn khoảng 90–110% độ dài trung bình.
- **Trung bình mỗi phần** (`split_average_seconds_by_parts`, phút:giây ở
  Cài đặt → Cắt video tự động, một ô riêng cho case chia 2/3/4/5 phần, mặc
  định 0 = tắt): khi chia N phần, tổng thời lượng giữ lại = giá trị của case N
  × N, tính sau speed và cắt đầu/cuối. Nếu nguồn còn dài hơn thì bỏ phần cuối
  dư; nguồn ngắn hơn thì dùng hết. Có event INFO ghi số giây bị bỏ.
- Zoom rộng/cao độc lập. Nếu hai hệ số khác nhau: scale vừa canvas rồi scale
  riêng từng chiều (chiều cao 140% cao lên thật, có thể giãn không đều). Nếu
  bằng nhau: dùng fit/crop/pad như cũ.
- Tên file: `{title}_{N}.mp4` trong `output_dir` của tài khoản (1 phần vẫn `_1`).
- Dọn file theo tài khoản (mặc định bật):
  - `delete_source_after_cut=1`: sau khi render xong **tất cả** các phần, xóa
    file `download` gốc. Nếu còn job `process` khác đang chờ/đang chạy cho cùng
    video thì job cuối cùng mới xóa.
  - `delete_rendered_after_upload=1`: chỉ xóa file `rendered` của phần đã có
    `upload_task` status `completed` (đã đánh dấu đã đăng), gồm đăng tự động,
    task `posting` chốt sau crash và bấm **Đánh dấu đã đăng** trong Hàng đợi.
    Chỉ xóa khi profile GPM của tài khoản đã đóng; nếu profile còn mở thì chờ,
    `_stop_profile_if_idle` gọi `UploadHandler.delete_posted_rendered()` ngay
    sau khi đóng profile để dọn các phần đã đăng. Không xóa khi còn
    `upload_task` khác ở trạng thái `pending`/`posting`/`test_ready` dùng cùng
    file. Lỗi xóa ghi event WARNING, không làm hỏng job. Đã xóa thì **Thu hồi
    đã đăng** không còn file để đăng lại.
- Caption overlay (bật bằng `overlay_enabled` của tài khoản):
  - Font **Arial Bold** (`arialbd.ttf`), fallback Arial.
  - Nền trắng bo góc 18px, ôm chữ, padding 10px, chữ đen.
  - Tự xuống dòng, tối đa 3 dòng, rộng tối đa 90% canvas, từ dài bị ngắt ký tự.
  - Đặt **phía trên video trong vùng đen**, chừa safe top 16% canvas để không
    đè thanh "For You" của TikTok; nếu video phủ kín canvas thì bám mép trên.
- Caption text trên video dùng `{title} ({part})`; 1 phần chỉ `{title}`.
- Video Short **không chèn caption overlay** dù tài khoản bật overlay; process
  ghi event INFO "Video short: không chèn caption overlay lên video". Phân loại
  Short dùng cùng quy tắc với bộ lọc download (≤180s, dọc/vuông).

## 6. Cấu hình theo tài khoản + ý nghĩa active

Cấu hình xử lý/đăng nằm trong tài khoản TikTok. Dialog tài khoản điền sẵn
default từ `Settings`; global còn là default/fallback. Caption cố định + AI
cấu hình chung ở Settings; tài khoản chỉ chọn nguồn caption và hashtag. Tài
khoản có thể bật **Chỉ điền hashtag lên mô tả** để bỏ title và part marker;
hashtag lấy từ AI khi nguồn caption là `ai`, ngược lại lấy ô Hashtag caption.
System prompt AI chọn theo `region` của tài khoản qua `ai_system_prompts`
(map ISO-2 → prompt); `ai_system_prompt` là prompt chung cho thị trường chưa
có prompt riêng.

- `active = 1`: dùng account cho route, cắt video và đăng.
- `region`: mã ISO-2 (ví dụ `US`, `MX`, `VN`); trống thì bỏ qua kiểm tra. Khi có
  giá trị, upload chỉ chạy nếu exit IP của GPM profile đúng quốc gia này.
  Dialog tài khoản dùng combobox search theo mã/tên (danh sách ISO-2 trong
  `mmo_app/regions.py`); gõ mã 2 ký tự cũng được.
- Dialog tài khoản: **GPM Profile** là combobox editable chọn từ danh sách
  profile đã tải (snapshot `gpm_profiles.json`), `tên — ID`; vẫn dán được ID
  trực tiếp. Chưa có danh sách nào thì giữ hành vi cũ (tự sinh `uuid4` khi ô
  trống). Sửa tài khoản giữ ID đã lưu kể cả khi GPM không chạy.
- Card tài khoản có nút **Nhân bản**: copy toàn bộ cấu hình sang tài khoản mới,
  tạo ở trạng thái tạm dừng để chọn profile rồi bật.
- Card tài khoản có nút **Test đăng video**: dialog nhập file video, **Title**,
  **Hashtag** (mặc định lấy hashtag tài khoản) và ô **Bấm đăng ở bước cuối**
  (mặc định không tích). App chạy luồng GPM/Playwright thật, ghi log từng bước
  (`TikTok manual upload`, `TikTok: ...`) vào Nhật ký. Caption khi test:
  title dòng đầu, toàn bộ hashtag dòng cuối; hashtag lỡ nằm trong ô title
  cũng được tách xuống dòng cuối; app log nguyên caption
  (`TikTok manual upload caption:`) trước khi gõ. Không tích: vẫn tải
  video, chờ TikTok xử lý xong và nút Đăng active rồi dừng trước bước bấm
  đăng, đóng profile. Có tích: bấm Post như upload thật.
  Chỉ tăng `posts_today` khi thật sự đăng. Profile do app mở luôn được đóng
  sau test, kể cả khi test lỗi. Lỗi test (kể cả timeout) ghi đầy đủ vào Nhật
  ký mức ERROR; toast lỗi giữ 15 giây kèm nhắc xem Nhật ký.
- `active = 0`:
  - **Vẫn** tải video, kêu chuông, cắt/render theo đúng cấu hình tài khoản
    (speed, zoom, split, overlay, background, caption, AI, output).
  - **Không** tạo `upload_tasks` mới, không mở GPM profile, không đăng.
  - Job upload đã có trong queue sẽ báo `ManualAction`: tài khoản đang tắt.
  - Dùng link video vẫn chạy download/process cho tài khoản theo ID, nhưng
    không tạo upload task khi tài khoản inactive.
  - Video đã xử lý trong lúc tắt **không tự vào queue lại** khi bật lại; thêm
    lại link video thì tái dùng file + caption cũ và tạo upload task (nếu tài
    khoản đã bật).

Caption khi đăng:

- Cấu hình caption cố định + AI (URL/key/model/system prompt) nằm ở
  **Cài đặt → Caption mặc định**. Tài khoản TikTok chọn **Nguồn caption** trong
  dialog Sửa tài khoản, nhóm **Tài khoản**: `Theo Cài đặt chung` (để trống),
  `Caption cố định`, hoặc `Sinh caption bằng AI`.
- Caption/hashtag được sinh **một lần khi bắt đầu process** (title đã có), trước
  khi render các phần; không gọi AI lặp lại cho từng phần. AI thành công ghi event
  `AI đã sinh caption/hashtag cho video: ...`.
- `caption_mode` global là mặc định; mode của tài khoản ghi đè nếu có.
  `caption_text` global được ưu tiên, fallback cột `caption_text` cũ của tài khoản.
- Caption fixed dùng `caption_text`; nếu trống thì dùng title YouTube
  (+ `({part})` nếu nhiều phần) rồi hashtag của tài khoản ở dòng dưới.
- AI dùng OpenAI-compatible: global config trước, field trống fallback cột AI cũ
  của tài khoản; lỗi thì fallback caption fixed/title/hashtag.
- Caption AI có cấu trúc: title YouTube dòng đầu, nội dung AI ở giữa và toàn
  bộ hashtag gom về **dòng cuối** (AI trả hashtag ở đầu/giữa dòng cũng được
  tách ra, tránh hashtag chen vào giữa title/nội dung); `({part})` gắn vào
  dòng title.
- Hashtag vẫn lấy từ tài khoản TikTok.
- Không còn dùng `caption_include_title`, `caption_include_hashtags`,
  `hashtag_source` cho flow tài khoản; các field này chỉ còn trong Settings cũ.
- Các cột `caption_text`, `ai_api_*` trong `tiktok_accounts` là legacy, không còn
  hiện trong dialog tài khoản; chỉ dùng làm fallback khi Cài đặt chung trống.

## 7. Pipeline song song

`PipelineOrchestrator` spawn 3 nhóm worker thread, mỗi nhóm claim riêng loại job:

- `max_download_workers` — mặc định **2**
- `max_process_workers` — mặc định **1**
- `max_upload_workers` — mặc định **1**

Chỉnh ở **Cài đặt → Hệ thống** (1–10). Worker count chỉ đọc lúc `start()`;
đổi xong phải Dừng → Bắt đầu. Các video khác nhau có thể overlap tải/xử lý/đăng;
thứ tự từng video vẫn download → process → upload.

- `failed_job_policy` (**Cài đặt → Hệ thống → Khi job lỗi**): `retry` = tự thử
  lại job lỗi có backoff đến `max_attempts` (mặc định 3); `manual` =
  `manual_action`, job nằm ở **Cần xử lý** chờ Thử lại/Bỏ qua; `skip` =
  `cancelled` rồi worker chạy job kế. Cả 3 đều ghi `job_events` WARNING/ERROR
  và không chặn các job khác. Lỗi `ManualAction` luôn dừng job để chờ người
  dùng, không theo cờ này. Riêng job `download` lỗi yêu cầu cookie YouTube
  (`Sign in to confirm`, `--cookies`, file cookie thiếu) luôn dừng ngay ở
  `failed`, không retry dù chọn `retry`.

- **Cài đặt → Dọn dẹp file** có 2 nút thủ công: xóa tất cả file `download`
  (video gốc đã tải) hoặc tất cả file `rendered` (video đã cắt). Bấm nút là
  hiện hộp xác nhận, đồng ý thì xóa ngay, **không cần bấm Bắt đầu** pipeline.
  Khi pipeline đang chạy, nút chỉ chạy nếu `pipeline_has_active_jobs()` = false
  (không job `queued`/`leased`/`retry_wait` và không `upload_tasks`
  `pending`/`posting`); còn bận thì báo cảnh báo, không xóa. Khi pipeline đã
  dừng thì không cần điều kiện này; hộp xác nhận không hoàn tác là đủ. Chỉ xóa
  file trên đĩa theo `artifacts.path`, giữ lịch sử DB; toast + Nhật ký ghi số
  file đã xóa.

Upload cùng một tài khoản bị khóa bằng `threading.Lock` cấp class
(`UploadHandler._account_lock`), tránh mở trùng GPM profile. Manual upload dùng
chung khóa này.

## 8. Dùng link video

- Nút **Dùng link video** trên card tài khoản → nhập link YouTube.
- `YouTubeService.video_id_from_url` nhận `watch?v=`, `youtu.be`, `shorts`, `live`.
- `queue_video_link`: tạo/tái dùng `media_items`, lưu `channel_id` YouTube thật
  của video lấy từ yt-dlp (fallback `test_account_<id>` khi không lấy được) để
  Nhật ký, bảng Video và panel Hoạt động tính video là của kênh đó; enqueue
  download với payload `{"test_account_id": id}` (không còn `is_test`) và key
  `link:<account_id>:<video_id>:<time_ns>`.
- Download/process mang payload `test_account_id` để route thẳng tài khoản đã
  chọn, kể cả khi tài khoản inactive (vẫn tải/cắt, chỉ chặn upload task).
- Sau khi tải xong, link cũng prewarm GPM profile của đúng tài khoản đã chọn
  nếu tài khoản `active=1` và `publish_enabled` cho phép đăng. Payload
  `is_test=1` thì không mở profile.
- Dùng link không áp dụng **Khung giờ bỏ qua** / **Nhận video thứ trong tuần**
  của kênh: người dùng đã tự chọn video và tài khoản nên video vẫn tải và xử
  lý, không bị `skipped` theo khung giờ nhận.
- Output vào `output_dir` của tài khoản; process xong tạo upload task thật
  (`is_test=0`, status `pending`) và enqueue upload job. Tài khoản `active=1`
  thì pipeline đăng bình thường; `active=0` thì không tạo upload task.
- Thêm lại cùng link sẽ tái dùng kết quả cũ: đủ file `rendered` + caption trong
  `media_items` thì tạo/tiếp tục upload task và upload job ngay (không tải/cắt
  lại); chỉ còn file `download` thì enqueue `process` với key mới; không còn
  file nào thì tải lại. Process job của link có key `...:link:<time_ns>` nên
  không bị job cũ đã completed chặn.
- UploadHandler vẫn có guard không bao giờ đăng task `is_test=1` (chỉ còn job
  test cũ trong DB).

## 9. Chuông, thời gian, UI

- Chuông kêu **ngay khi nhận video mới** (discover), dùng `notification_sound`
  của tài khoản nhận video (hoặc tài khoản test với luồng dùng link); trường
  hợp chưa phân loại được video thì kêu sau khi tải xong. Hỗ trợ WAV/MP3
  (MP3 convert tạm qua ffmpeg). Tài khoản
  có `bell_enabled=0` (checkbox "Bật chuông khi nhận video mới", mặc định
  bật) thì không kêu chuông.
- Chuông lặp theo `notification_bell_seconds` (mặc định 15 giây, sửa ở Cài đặt
  chung), nút **Tắt chuông** ở status bar khi đang kêu.
- Panel Trạng thái hoạt động hiện số job đang chạy và đang chờ của từng tầng,
  ví dụ `Tải video: Đang chạy (1) · 2 chờ`.
- Mọi thời gian UI hiển thị theo **UTC+7** (`format_local_time`,
  `local_today`). KPI hôm nay và biểu đồ 7 ngày cũng theo UTC+7.
- Biểu đồ **Video đã đăng** có combobox khoảng thời gian (7/14/30 ngày gần
  nhất, mặc định 7) và lọc theo tài khoản TikTok (mặc định Tất cả); cột bo góc
  trên, lưới trục và màu lấy từ theme, nhãn ngày tự thưa khi 14/30 ngày.
- Giao diện (2026-11-15): bảng màu sáng/tối làm lại theo token (`theme/tokens.py`),
  QSS phủ đủ combobox popup, checkbox, progress, menu, tooltip, splitter; chữ
  tiêu đề trang 20pt, tiêu đề trong card 12pt; nav active có vạch nhấn; card,
  bảng, ô nhập có focus/hover/disabled rõ ràng. Callback theme: badge trạng thái
  và màu tầng pipeline dùng QSS property (`statusKind`, `stageState`) nên đổi
  màu đúng theo theme.
- Tổng quan: nút **Tạm dừng**, **Kill job** (đỏ, xác nhận trước khi dừng job
  đang chạy), **Bắt đầu**.
- Trang **Hàng đợi job**: bảng toàn bộ `jobs` (mã, loại, video, trạng thái,
  lần thử/thử tối đa, tạo lúc, cập nhật, lỗi), mới nhất trước, màu trạng thái
  Lỗi/Cần xử lý/Đã hủy/Hoàn tất; chọn dòng rồi bấm **Thử lại**/**Bỏ qua** cho
  job `manual_action`/`failed`; `Làm mới` giữ trang hiện tại, mở lại tab tự
  refresh.
- Trang **GPM Profile**: bảng chỉ đọc profile GPM (tên, ID, trình duyệt,
  proxy, ghi chú) đọc từ GPM API v3 khi mở trang hoặc bấm **Làm mới**; dùng
  `gpm_api_url` + cổng thật trong `api_port.dat` cạnh `gpm_exe_path`. GPM Login
  phải đang chạy; lỗi hiện ngay dưới header. Ctrl+C copy được ID.
- Dashboard có card **Hiệu năng máy** + thanh trạng thái hiện **tài nguyên
  tool đang dùng**, cùng nguồn sample mỗi 3 giây trong thread nền:
  - Card: CPU máy %, RAM máy dùng/tổng, GPU % + VRAM (best-effort qua
    `nvidia-smi`), dung lượng trống ổ chứa `output_dir`, và dòng Tool.
  - Thanh trạng thái: máy CPU %, RAM dùng/tổng, GPU %, dung lượng trống ổ
    output, rồi tới Tool: CPU %, RAM, số tiến trình của app + toàn bộ tiến
    trình con (`ffmpeg`, `yt-dlp`, Playwright driver). CPU tool là % toàn máy
    kiểu Task Manager (tổng thời gian CPU các tiến trình / thời gian / số
    core), RAM là tổng working set. Chrome do GPM mở không phải tiến trình con
    nên không tính. Sample đầu tiên trả CPU 0% (chưa có mốc so sánh).
  Không dùng psutil: Toolhelp32 snapshot, `GetProcessTimes`,
  `GetProcessMemoryInfo`, `GetSystemTimes`, `GlobalMemoryStatusEx` qua ctypes.
- UX: `Ctrl+1..9` chuyển trang, `Ctrl+R` làm mới trang hiện tại (tooltip nav ghi
  phím tắt); con trỏ chờ khi Start/Pause; toast xếp chồng + fade-in 160ms, tối đa
  rộng 480px; phụ đề trang tự xuống dòng; bảng Nhật ký tự ngắt dòng và giãn chiều
  cao dòng, cột nội dung co giãn theo cửa sổ.
- Panel phải **Trạng thái hoạt động**:
  - Refresh 1 giây; 3 tầng Tải/Xử lý/Đăng.
  - Kéo vách ngăn để co kéo độ rộng (tối thiểu 240px), ghi nhớ kích thước.
  - Đang chạy: progress + danh sách **mỗi task 1 dòng** (video, kênh, tài khoản,
    ETA riêng); ETA dựa median 10 job hoàn tất gần nhất cùng loại.
  - Chờ/vàng, hoàn tất ✓ xanh, lỗi ✕ đỏ, cần can thiệp !
  - 20 hoạt động gần nhất dạng card nền xen kẽ; giờ xanh `#2563EB`, nội dung
    weight 600.
  - Nút topbar **Hoạt động** ẩn/hiện, ghi nhớ trạng thái.
  - Panel **Trạng thái hoạt động** nằm trong `QSplitter`; kéo vạch chia để đổi
    rộng. `_PageStack.minimumSizeHint()` chỉ trả chiều cao (không lấy minimum
    ngang lớn nhất của các trang) để splitter kéo được cả khi cửa sổ hẹp.
- Cỡ chữ hiển thị: nút **A− / A+** ở topbar, 8–16pt (mặc định 10pt), phóng
  theo tỉ lệ toàn bộ font trong QSS và chiều cao dòng bảng; ghi nhớ ở
  `QSettings` (`ui/font_pt`). Trang Nhật ký tự giãn dòng theo nội dung/font.
- Bảng:
  - `CopyableTable` cho video/kênh/queue/logs; click chọn ô; Ctrl+C (hoặc chuột
    phải → **Sao chép**) copy ô/vùng chọn. Hover ô chỉ hiện tooltip khi ô bị cắt
    chữ (bảng Nhật ký giãn dòng đủ nội dung nên không hiện), tránh hộp tooltip
    lớn nháy lên bảng khi click qua các ô.
  - Kéo chuột trong ô có chữ bôi đen chữ như trên web: `CellTextSelection` phủ
    một QTextEdit chỉ đọc khớp nền/font/xuống dòng của ô, nên ô không đổi màu
    và không còn hộp editor xanh. Click (không kéo) chọn ô ngay khi nhấn chuột
    như bảng Qt thường; kéo quá ngưỡng mới chuyển sang bôi đen chữ; kéo ở ô
    rỗng vẫn chọn vùng ô như bảng thường. Nháy đúp không mở editor nữa.
    Ctrl+C copy phần bôi đen; không bôi đen thì copy toàn bộ nội dung ô.
    `Esc`, lăn chuột, cuộn/kéo cột hoặc click chỗ khác để đóng lớp bôi đen.
    Chuột phải → **Bôi đen chữ trong ô** mở lại lớp này và chọn hết nội dung ô.
    Muốn copy vùng nhiều ô vẫn dùng click ô đầu rồi Shift+click ô cuối (hoặc
    giữ Ctrl khi click); giữ Ctrl/Shift khi kéo giữ nguyên hành vi chọn vùng ô.
  - Bảng Kênh có 6 cột cuộn ngang bình thường (không đóng băng cột Thao tác).
  - Kéo cột, line lưới, màu xen kẽ (light `#FFFFFF/#EDF1F7`, dark
    `#131D2E/#1B2739`), hover cả dòng (light `#E6EEFF`, dark `#2B3E5C`).
  - Phân trang client-side mặc định **100 dòng/trang**, chọn 20/50/100.
  - Bảng Video/Hàng đợi/Job/Nhật ký/GPM Profile: bấm tiêu đề cột để sort toàn
    bộ danh sách (trước phân trang), bấm lại đổi chiều, bấm lần 3 bỏ sort và
    quay về thứ tự SQL (mới nhất trước). Mặc định giữ thứ tự SQL tới khi bấm.
    Trang Kênh đã có sort + lưu trạng thái.
  - Trang Nhật ký **không auto refresh**; có nút **Làm mới**, giữ trang hiện tại.
    Chỉ reset về trang 1 khi đổi search, mức độ hoặc tài khoản. Có cột **Tài
    khoản TikTok** và bộ lọc theo tài khoản; tài khoản suy ra từ upload task,
    `test_account_id`, rồi route kênh của video. Cột **Giờ vùng** đổi
    `created_at` UTC sang múi giờ đại diện của region tài khoản
    (`region_timezones.py`, ISO-2 → IANA, DST qua `QTimeZone`), kèm mã region;
    region trống thì để trống. CSV xuất thêm `region`, `region_time`.
    Panel **Hoạt động** vẫn refresh 1 giây.
- Kích thước/vị trí cửa sổ lưu ở QSettings `ui/size`, `ui/position`; khi mở lại
  được kẹp vào vùng màn hình khả dụng (chừa 8px viền), không còn tràn ra ngoài
  hoặc mở lệch khỏi màn hình. Cửa sổ đóng khi đang maximize lưu `normalGeometry`.
- Chuột không đổi giá trị `QSpinBox/QDoubleSpinBox/QComboBox` (wheel guard
  trong `main_window.run`).
- Cài đặt → **GPM profile**: ô đường dẫn `GPMLogin.exe` (lưu
  `gpm_exe_path`), GPM API URL và tự đóng/mở lại profile. Không còn ô thời
  gian chờ VPN; app dùng bậc chờ cố định 10/20/30/30/30 giây. Khi lưu, nếu file
  `api_port.dat` nằm cạnh exe và URL là localhost thì API URL được đổi sang
  đúng cổng GPM đang ghi (ví dụ 12554 thay vì mặc định 9495). Nút **Tải danh
  sách profile** gọi GPM API v3 `/api/v3/profiles`; tải thành công thì lưu
  snapshot vào `<data_dir>/gpm_profiles.json`, tải lỗi thì giữ danh sách đang
  hiện. Tab **GPM Profile** cũng làm vậy: lỗi API thì giữ bảng hiện tại, nếu
  chưa có thì hiện snapshot gần nhất kèm ghi chú. App không tự mở GPMLogin;
  phải mở GPMLogin trước.
- Cài đặt → File cookie YouTube: chọn file Netscape `.txt`; nếu có file thì
  download luôn dùng `cookiefile`, không phụ thuộc `use_vpn_for_youtube`.
  File không tồn tại thì không lưu và báo lỗi.
- Cài đặt → **Tải sớm theo thông báo YouTube trên Windows** (mặc định bật):
  đọc toast của Chrome/Edge/Cốc Cốc trong Windows Notification, chỉ kênh đang
  theo dõi; video trùng WebSub tự bỏ qua. Trình duyệt phải bật thông báo YouTube.
- Cài đặt → **Chất lượng tải video**: `best` (mọi độ phân giải, file lớn nhất),
  `av1_1080` (AV1 1080p, nhỏ nhất), `h264_1080` (H.264 1080p, tương thích),
  `av1_720` (AV1 720p, nhẹ nhất), `h264_720` (H.264 720p, nhẹ và tương thích).
  Đầu ra cuối vẫn 1080×1920.
- Mỗi tài khoản TikTok có **Chất lượng tải video** riêng trong dialog tài
  khoản, mặc định **Theo Cài đặt chung**. Khi tải, tài khoản nhận video
  (`media_items.upload_account_id`; video dùng link hoặc task test thì
  `test_account_id` trong job) thắng; để trống thì dùng Cài đặt chung.
  Kênh có nhiều tài khoản khác chất lượng: video đã gán tài khoản ở bước nhận
  video nên dùng đúng chất lượng của tài khoản đó.
- Cài đặt → **Tự chạy Cloudflare quick tunnel**: bật để app tự tải cloudflared,
  chạy tunnel và dùng URL cho WebSub; không cần nhập domain. Mặc định tắt.
- Cài đặt → **Cập nhật yt-dlp / Cập nhật cloudflared**: mỗi binary chọn riêng
  Tắt / Chỉ kiểm tra và báo / Tự tải và cài, mặc định tắt. Chế độ kiểm tra hiện
  nút **Cập nhật** riêng từng binary ở thanh trạng thái. Mỗi dòng có nút
  **Kiểm tra** hiện version hiện tại + mới nhất và **Cập nhật ngay** nếu lệch.
  Kiểm tra tối đa 1 lần/ngày; không cài khi job đang chạy. Nút Cập nhật khi
  cloudflared đang chạy sẽ dừng quick tunnel, cài rồi bật lại và resubscribe.
- Kênh theo dõi: nút Sửa/Tạm dừng/Xóa nằm ở cột cuối **cùng bảng**; Làm mới
  cạnh Thêm kênh. Nút **Sửa** mở `ChannelDialog` chỉnh tài khoản TikTok nhận
  video, **Video tải về** (`Tất cả` / `Chỉ video dài` / `Chỉ video Short`) và
  nhóm cấu hình xử lý: tích **Theo tài khoản TikTok** (mặc định) thì tốc độ,
  zoom, bỏ đầu/cuối lấy từ tài khoản và các ô bị khóa; bỏ tích để đặt
  **Tốc độ video**, **Zoom** rộng/cao, **Bỏ đầu/cuối** (giây) riêng cho kênh.
  Nhóm **Khung giờ bỏ qua** dạng hàng: mỗi khung chọn **Từ**/**Đến** bằng
  ô giờ `HH:MM` (UTC+7, hỗ trợ qua nửa đêm như 22:00-06:00), nút **+ Thêm
  khung** và **✕** xóa từng khung. Dải 24h bên dưới tô màu các giờ bị chặn.
  Ngay dưới là **Nhận video thứ trong tuần**: 7 ô tích `T2`…`T7`, `CN` chọn
  các thứ được nhận video; bỏ trống = nhận mọi ngày. Ngày tính theo lúc nhận
  video (UTC+7); video nhận ngoài các thứ đã tích bị bỏ qua.
  Không còn nhập chuỗi tự do; giờ bắt đầu trùng giờ kết thúc thì chặn lưu.
  Enter trong ô giờ không kích hoạt lưu; chỉ bấm nút **Save** mới lưu.
  Cột **Cấu hình xử lý** hiện tốc độ + zoom hiệu dụng, trim, khung giờ bỏ
  qua và các thứ được nhận video nếu có, nhãn lọc Short nếu có. Thêm/bật lại kênh tự gọi refresh WebSub
  subscription ngay.
  Bấm tiêu đề cột để sắp xếp toàn bộ danh sách (không chỉ trang hiện tại);
  bấm lần 3 bỏ sắp xếp và quay về thứ tự mặc định. Cột Thao tác không sắp xếp.
  Cột và chiều sắp xếp lưu trong QSettings `ui/channels_sort` (`-1` = bỏ sort)
  nên mở lại app vẫn giữ nguyên. Độ rộng cột cũng được lưu
  (`ui/channels_widths`) và khôi phục khi mở app.
- Log job có chi tiết:
  - `Bắt đầu tải video: {title} | Tài khoản TikTok: {account} | Kênh: {channel}`
  - `Bắt đầu xử lý video: ... | Tài khoản TikTok: ... | Kênh: ...`
  - `Bắt đầu đăng TikTok: ... | Tài khoản TikTok: ... | Kênh: ...`
  - `Hoàn tất tải video/xử lý video/đăng TikTok: ... | Thời gian xử lý:
    {45 giây / 2 phút 5 giây}` — đo từ lúc bắt đầu job đến khi hoàn tất, nên
    tách riêng được thời gian tải và thời gian cắt/render.
  - Bảng Nhật ký xen kẽ dòng màu đậm hơn (`QTableWidget#logsTable`, token
    `table_alt`) để dễ đọc; các bảng khác giữ màu xen kẽ cũ.
  - Tài khoản hiển thị là tài khoản test trong payload, nếu không có thì tài
    khoản route của kênh YouTube.
  - `Xử lý xong phần N/M: {tên file} — sẵn sàng đăng TikTok | Tài khoản TikTok:
    {account} ({đường dẫn}) | Thời gian cắt: {12 giây / 1 phút 5 giây}`
    ghi ngay sau mỗi phần render xong, không chờ đủ các phần.
  - `AI đã sinh caption/hashtag cho video: {title}` rồi xuống dòng caption
    hoàn chỉnh; log trang Nhật ký tự giãn chiều cao dòng khi có xuống dòng.
  - Nhập caption/hashtag chỉ ghi **một dòng/video**:
    `TikTok: đã nhập caption và hashtag (N/M hashtag)`; không log từng hashtag
    đang nhập/đã chọn. Hashtag không khớp gợi ý vẫn ghi WARNING riêng.

- **Thông báo Telegram** (`mmo_app/telegram.py`): cấu hình chung ở
  Cài đặt → **Bot token** + **Chat ID** (để trống = tắt). Thread `telegram`
  quét 30 giây/lần; khi mọi phần của một video nguồn đã kết thúc (không còn
  job process `queued/leased/retry_wait` của video, không còn job upload
  `queued/leased/retry_wait` của cặp video+tài khoản) và có **ít nhất 1
  phần** `completed` (`is_test=0`), app ghi 2 tin vào
  `telegram_outbox`: **Thông báo đã đăng** gửi ngay, **Thông báo kiểm tra**
  hẹn sau 2 giờ 15 phút. Nội dung dùng tên + `tiktok_url` của tài khoản:
  `... đã đăng {x}/{y} phần thành công lúc HH:MM dd/mm/YYYY` (UTC+7), với
  `x` = số phần `completed`, `y` = tổng số phần của cặp video+tài khoản
  (gồm phần `cancelled`, kể cả phần bị hủy do lỗi upload), nên khi có phần
  lỗi thì `x<y`. Khi người dùng bấm **Thử lại đăng** và có phần mới
  `completed` sau tin trước, app ghi thêm tin **Thông báo đăng thử lại**
  (`đã đăng thử lại {x}/{y} phần thành công`); các lần thử lại sau cập nhật
  và gửi lại chính dòng `kind='retry'` thay vì thêm dòng mới. Gửi qua Bot
  API bằng
  `urllib`; lỗi thì retry ở vòng sau. Chỉ tạo tin cho video có ít nhất 1
  phần `posted_at` từ
  `Settings.telegram_enabled_at` (đặt khi lưu cấu hình hoặc lần chạy đầu), nên
  video đăng trước khi bật không sinh tin. Mỗi lần `start()`,
  `purge_stale()` xóa tin chưa gửi không còn task completed sau mốc (dọn tin
  cũ do bản trước xếp hàng); tin đã gửi không đụng. Thread chạy khi app đã Bắt
  đầu và dừng khi Tạm dừng; tin quá hạn được gửi bù ở lần bật kế tiếp. Task
  test và task không có tài khoản không sinh tin. Bấm Lưu cài đặt khi
  token/chat ID thay đổi: gửi 1 tin thử `Đã kết nối thông báo Telegram.`
  (thread riêng, không chặn UI; lỗi ghi vào Nhật ký), xóa các tin chưa gửi
  của cấu hình cũ và đặt lại mốc `telegram_enabled_at`; tin đã gửi giữ nguyên
  để chống trùng. Cùng thread quét `job_events`: mọi event mới có level
  `ERROR`/`WARNING` được gom thành **một tin** `Lỗi / Cảnh báo MMO App` mỗi
  vòng 30 giây (mỗi event một dòng `[LEVEL] HH:MM dd/mm/YYYY nội dung`, cắt
  500 ký tự/dòng) để không spam và không vượt giới hạn Bot API. Mốc là id
  event lớn nhất lúc `start()`, nên lỗi cũ không gửi lại khi khởi động lại;
  bỏ qua event `Gửi tin thử Telegram...` của chính bot.

## 10. WebSub / Cloudflare

- WebSub push và **thông báo YouTube trên Windows** cùng phát hiện video mới;
  cái nào tới trước thì tải trước, `media_items.youtube_video_id` UNIQUE +
  `INSERT OR IGNORE` đảm bảo không tạo trùng. Không còn RSS fallback.
- Khung giờ bỏ qua theo kênh: `YouTubeService.discover` lấy **thời điểm nhận
  video** (WebSub push hoặc lúc đọc thông báo Windows; khi test có thể truyền
  `received_at`), đổi sang UTC+7 rồi so với `skip_hours` của **mọi** route gắn
  với kênh; chỉ khi tất cả tài khoản đều từ chối thì mới lưu video
  `status='skipped'` + lý do và không tạo job download. Áp dụng tương tự cho
  `post_weekdays`. Giờ đăng YouTube (`published_at`) chỉ để hiển thị, không
  tham gia lọc và không chuyển video đã nhận sang `skipped` nữa.
- WebSub server mặc định `127.0.0.1:8000`, callback `/webhook`. Tích chọn
  `webhook_random_port` thì mỗi lần WebSub khởi động (Bắt đầu, lưu thay đổi
  WebSub) chọn ngẫu nhiên một port trống trong 49152–65535 (thử lại khi trùng);
  quick tunnel và log dùng port thật đang lắng nghe qua `WebSubService.port`.
- Domain public lấy từ `settings.websub_public_domain`: domain cố định trong Cài
  đặt, hoặc URL Cloudflare quick tunnel khi bật `cloudflare_quick_tunnel`.
- Quick tunnel (tùy chọn, mặc định tắt): khi bấm Bắt đầu app tự tải
  `cloudflared.exe` nếu thiếu, chạy `cloudflared tunnel --url
  http://127.0.0.1:<port> --no-autoupdate`, đọc URL `*.trycloudflare.com` và
  dùng làm callback WebSub. URL đổi mỗi lần Bắt đầu; tunnel dừng khi Tạm dừng/tắt
  app. WebSub server nội bộ được bật trước để `/health` sẵn sàng.
- Ổn định trước khi subscribe: sau khi có URL, `start` gọi
  `GET {URL}/health` (timeout 10 giây, bỏ qua proxy) tại các mốc **30, 45, 60
  giây** kể từ lúc bắt đầu chờ ổn định. Chỉ khi health OK ở một mốc app mới đặt
  `started=True` và bắt đầu renew/subscribe WebSub; trượt cả 60 giây thì báo
  lỗi "chưa ổn định" và dừng tunnel.
- Health check định kỳ: thread `cloudflare-tunnel-monitor` gọi `GET {URL}/health`
  lúc 5 phút, sau đó 10 phút, 20 phút và giữ 20 phút giữa các lần. Một lần lỗi
  hoặc tiến trình cloudflared chết thì app tự dừng và chạy lại tunnel để lấy URL
  mới, rồi tự subscribe lại WebSub. Lỗi khi tạo lại thì thử lại với backoff
  30 giây → 1 phút → 2 phút → 2 phút 30 giây (giữ 2 phút 30 giây); thành công
  thì backoff về 30 giây và chu kỳ health check về 5 phút. Mọi bước ghi vào
  Nhật ký/Bảng hoạt động (INFO/WARNING/ERROR) và thanh trạng thái hiện URL hoặc
  trạng thái "đang tạo lại kết nối".
- Cloudflare giới hạn tạo quick tunnel (HTTP 429 `Tunnelstore request failed`):
  `start` báo lỗi ngay khi thấy dòng 429 thay vì chờ hết 30 giây, kèm hướng dẫn
  đợi 5–15 phút hoặc dùng domain/Cloudflare Tunnel cố định. Khi monitor tạo lại
  gặp 429 vẫn thử lại theo backoff chung (tối đa 2 phút 30 giây).
- Vẫn có thể dùng Cloudflare Tunnel cố định trỏ `http://127.0.0.1:8000` và nhập
  domain trong Cài đặt như cũ.
- WebSub push chỉ ảnh hưởng độ trễ phát hiện video, không ảnh hưởng tốc độ tải.
- Một luồng `websub-scheduler` renew subscription theo `websub_renew_interval_seconds`
  (mặc định 3600s); lần renew đầu sau mỗi lần Bắt đầu dùng `force=True`.
- `WebSubService.renew_due` có lock + chống gửi trùng trong 300s cho cùng kênh/callback.
- Kênh mới: route dùng ngay; WebSub subscription được refresh ngay khi app đang chạy,
  YouTube xác minh async. Nếu lỗi/không chắc: Dừng → Bắt đầu để force renew.
- Xóa/tạm dừng kênh chưa unsubscribe WebSub; subscription cũ có thể còn đến hết hạn.
  Notification từ kênh đang tạm dừng (hoặc không còn trong DB) bị bỏ qua: không tạo
  `media_items`, không enqueue download/process.

## 11. File quan trọng

```text
mmo_app/
  services.py              # download/process/upload/GPM/WebSub pipeline
  updater.py               # tải/verify/thay yt-dlp.exe, cloudflared.exe
  tunnel.py                # Cloudflare quick tunnel cho WebSub
  application.py           # vòng đời app, WebSub refresh, binary updater
  database.py, schema.sql  # DB + migration
  settings.py              # Settings + defaults
  telegram.py              # outbox + gửi thông báo Telegram
  websub.py                # HTTP callback, subscribe/renew
  youtube_notifications.py # fast path: đọc toast YouTube trong Windows WPN DB
  ui/
    main_window.py         # shell, panel, tray, wheel guard
    components/            # ActivityPanel, CopyableTable, DataTable, TablePager, ...
    pages/                 # dashboard/accounts/videos/channels/queue/jobs/logs/settings
    dialogs/               # AccountDialog, ChannelDialog
    services/repository.py # SQL cho UI, format UTC+7, pipeline_activity/ETA
    theme/tokens.py        # QSS light/dark
CLAUDE.md                  # hướng dẫn ngắn tự nạp mỗi phiên
tests/test_pipeline.py     # phần lớn test pipeline/UI
tests/test_telegram.py     # outbox + nội dung tin Telegram
```

`mmo_app/ui/` đã commit trong `f243dcc` trên nhánh
`feat/pyside6-pipeline`; nhánh đã có trên `origin`. Sau commit đó còn nhiều
file sửa chưa commit (CUDA, caption global, download quality, cookie, UI table).
`dist_preview/` đã nằm trong `.gitignore`.

## 12. Việc còn dở / rủi ro

1. **Selector TikTok** phần upload đã ưu tiên `data-e2e`/cấu trúc; các selector
   còn bám text (chọn video, nút Post, vài fallback) vẫn cần rà tiếp. Xem
   `NOTES_SELECTOR_LOCALIZATION.md`.
2. `mmo_app/desktop.py` là UI Tkinter cũ, còn field CDP; không dùng. Cân nhắc xóa.
3. `HUONG_DAN_SU_DUNG.md`, `FLOW_UPLOAD_TIKTOK.md`,
   `LUONG_HOAT_DONG_CONG_NGHE_DEV.md`, `README.md` còn mô tả RSS/CDP; chưa cập
   nhật WebSub-only và GPM.
4. `placeholder_page.py` không dùng; xóa khi tiện.
5. Đổi cấu hình xử lý/caption không reprocess video đã xử lý; muốn áp dụng phải
   chạy lại/test lại.
6. Tài khoản tắt: video đã cắt không tự tạo upload task khi bật lại.
7. ETA chỉ là median lịch sử, không chính xác theo dung lượng video.
8. Phân trang là client-side; repository vẫn fetch tối đa 500 dòng (logs export
   10000), chưa lazy-load server-side.
9. Cột thao tác kênh nằm cuối bảng, có thể phải cuộn ngang khi cửa sổ hẹp;
   không phải frozen column.
10. Xóa kênh không unsubscribe WebSub.
11. `caption_include_title`, `caption_include_hashtags`, `hashtag_source` là cấu
    hình cũ, không còn ảnh hưởng flow tài khoản.
12. Upload song song phụ thuộc GPM API; nếu lỗi khi tăng worker, hạ
    `max_upload_workers = 1`.
13. yt-dlp 2026 cần JS runtime cho challenge `n` của YouTube. App tự dùng
    `deno`/`node`/`bun` nếu có trong PATH (`DownloadHandler.js_runtime_options`).
    Máy build cần runtime này, hoặc bundle vào `tools/runtime`.
14. CUDA cần ffmpeg có `scale_cuda`, `pad_cuda`, `overlay_cuda` và driver NVIDIA
    tương thích; bản không hỗ trợ sẽ fallback CPU. Đo trên RTX 3050 Laptop:
    ~3–4.7x nhanh hơn CPU cho video 30s, file lớn hơn do CQ 23.
15. Không chain hai `scale_cuda` liên tiếp: build ffmpeg hiện tại cho frame xanh.
    Zoom rộng/cao lệch dùng 1 `scale_cuda`, `hwdownload`, scale CPU, crop/pad,
    rồi `hwupload_cuda` (`cuda_video_filter`).
16. `caption_text` và `ai_api_*` trong `tiktok_accounts` là legacy; dialog tài
    khoản không còn sửa các cột này. Caption/AI lấy từ Settings trước, cột tài
    khoản chỉ fallback.
17. Máy hiện chưa có AI API key; chọn source AI mà thiếu key sẽ fallback caption
    fixed/title và ghi warning.
18. Render có watchdog thời gian: CUDA tối thiểu 300s, CPU tối thiểu 900s
    (theo độ dài phần). Quá hạn thì kill ffmpeg, xóa file mp4 dở và fallback
    CPU; không còn treo tới timeout 7200s khi driver/NVENC đứng (0% CPU,
    file thiếu `moov`).
19. Worker tự `recover_expired_leases()` mỗi 30s khi pipeline chạy; dashboard
    không tính job có lease đã hết hạn là "Đang chạy" (hiện "Đang chờ"). Tắt/mở
    lại app không còn job kẹt `leased` vĩnh viễn; luôn kiểm tra/kill
    `ffmpeg.exe` mồ côi trước khi chạy lại job đang dở.
20. `upload_tasks.scheduled_at` chưa được pipeline hay UI dùng; chưa hỗ trợ đặt
    lịch native TikTok (quyết định 2026-11-28: chỉ giữ cột, không làm tính năng).
21. Quick tunnel dùng URL `*.trycloudflare.com` ngẫu nhiên, đổi mỗi lần Bắt đầu
    và mỗi lần tự tạo lại sau sự cố; health check định kỳ 5–20 phút nên có thể
    gián đoạn tới lần check kế tiếp cộng backoff tối đa 2 phút 30 giây/lần thử.
    Không dùng quick tunnel cho production cần URL ổn định; dùng
    domain/Cloudflare Tunnel cố định khi cần.
22. Auto-update binary mặc định tắt; kiểm tra GitHub tối đa 1 lần/ngày
    (unauthenticated API 60 request/giờ). Cloudflared chỉ được thay khi tunnel
    không chạy, nên app chạy dài ngày cần Dừng/Bắt đầu để áp bản mới.
23. Khi bật quick tunnel, lần Bắt đầu đầu tiên có thể tải cloudflared (~vài chục
    MB) nên chậm hơn; lỗi mạng làm Start thất bại với thông báo rõ.
24. Fast path thông báo chỉ hiệu lực khi trình duyệt còn bật thông báo YouTube và
    Windows cho app hiện toast; tắt thông báo/Windows Focus Assist có thể chặn
    ghi toast. Toast loại video-id được khớp kênh theo tên kênh trong DB (kênh
    đổi tên có thể lọt, WebSub vẫn bắt), toast channel-id khớp trực tiếp ID.
    Video live/premiere bị bỏ qua và chờ WebSub. Không đọc lại thông báo cũ sau
    mỗi lần Bắt đầu.

## 13. Quyết định không nên phá

- UI chỉ là tầng hiển thị; SQL gom ở `UIRepository`, logic nghiệp vụ ở core.
- Mọi timestamp DB là UTC; UI đổi UTC+7, không lưu giờ local.
- Job idempotency key phải giữ ổn định; test job dùng key riêng để chạy lặp.
- Upload luôn qua GPM profile; không quay lại CDP.
- Task test `is_test` tuyệt đối không được đăng.
- Bắt đầu app tuyệt đối không tự chạy lại job chưa xong (mọi loại job, mọi
  phiên); job có sẵn lúc bấm Bắt đầu bị giữ ở `manual_action` trong **Cần bạn
  xử lý** cho tới khi bấm **Thử lại** hoặc **Bỏ qua**. Job upload cũ còn nhắc
  bấm **Thử lại đăng** trong Hàng đợi; muốn dừng hẳn thì bấm **Hủy đăng**
  (`cancelled`); task `posting` không bao giờ tự chạy lại.
- Tài khoản inactive vẫn dùng config để cắt; chỉ chặn GPM/đăng.
- Bộ lọc video dài/Short và cấu hình xử lý riêng (tốc độ, zoom, bỏ đầu/cuối)
  nằm ở `channel_route_sources` (theo kênh YouTube), không phải ở tài khoản
  TikTok. `follow_account=1` (mặc định) nghĩa là kế thừa toàn bộ từ tài khoản;
  `= 0` dùng giá trị riêng của kênh, speed kênh = 0 vẫn fallback về speed tài
  khoản.
- Khung giờ bỏ qua (`skip_hours`) tính theo lúc nhận video (UTC+7); video
  nhận trong khung bị `skipped` và không tạo job download. Thứ được nhận
  (`post_weekdays`, rỗng = mọi ngày) cũng tính theo ngày nhận video UTC+7.
  Giờ đăng YouTube không tham gia lọc. **Dùng link video** bỏ qua hai bộ lọc
  thời gian này vì người dùng đã chọn video và tài khoản bằng tay.
- Video Short không bao giờ chèn caption overlay lên hình.
- File video đặt tên `{title}_{N}.mp4`; caption `{title} ({N})` khi nhiều phần.
- Chỉ WebSub và thông báo YouTube trên Windows phát hiện video mới; không thêm
  RSS fallback hoặc scheduler renew thứ hai.
- Caption cố định + AI cấu hình chung ở Settings; tài khoản chỉ chọn nguồn caption
  (`''`/`fixed`/`ai`) + hashtag. AI sinh một lần trước khi render.
- Download mặc định `best`, nhưng phải giữ các lựa chọn `av1_1080`, `h264_1080`,
  `av1_720` cho người cần file nhỏ.
- CUDA: không chain `scale_cuda`; zoom lệch phải qua CPU crop/pad; lỗi fallback CPU.
- Không thêm hook nặng vào pipeline chỉ để phục vụ UI; panel đọc DB định kỳ.

## 14. Checklist phiên mới

1. Đọc `CLAUDE.md` + file này + 3 file `NOTES_*`/`SPEC_*`.
2. `git status` để biết phần chưa commit; nhánh hiện tại `feat/pyside6-pipeline`.
3. Chạy `unittest discover -s tests -v`; kỳ vọng tất cả test OK.
4. Nếu sửa pipeline, kiểm tra cả job download/process/upload và video dùng link.
5. Nếu sửa UI bảng, giữ chọn/copy một phần chữ, kéo cột, xen kẽ, phân trang
   100 dòng/trang, line lưới.
6. Nếu sửa caption, nhớ `{title} ({part})`, không dùng chữ "Phần" trong caption;
   tên file vẫn `{title}_{N}.mp4`; AI/hashtag sinh một lần trước render.
7. Nếu sửa account active, giữ quy tắc: inactive vẫn cắt theo config, chỉ chặn
   mở GPM/đăng.
8. Nếu sửa encoder/download/cookie, đọc mục 5, 9, 10 và 12 trước.
9. Chạy app thật để kiểm tra UI:
   `.\.venv\Scripts\python.exe main.py`
