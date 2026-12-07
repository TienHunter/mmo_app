# Ghi chú — Compose description TikTok + generate hashtag bằng AI

Ngày: 2026-11-10

## Đã làm

- Thêm cấu hình trong `Settings`:
  - `caption_include_title`, `caption_include_hashtags`
  - `hashtag_source` (`fixed` / `ai`)
  - `ai_api_url`, `ai_api_key`, `ai_model`, `ai_system_prompt`
- Thêm UI trong tab Cài đặt → Đăng TikTok cho các cấu hình trên.
- `ProcessHandler._route_uploads` giờ compose caption:
  - Dòng title: tên video YouTube + `(Part N)` khi có nhiều phần.
  - Dòng hashtag phía dưới (cố định hoặc generate bằng AI).
  - AI gọi OpenAI-compatible `chat/completions`, dùng system prompt + title,
    fallback về hashtag cố định nếu API lỗi.

## Chỉ điền hashtag (2026-12-06)

- Tài khoản có checkbox **Chỉ điền hashtag lên mô tả (bỏ title)**
  (`tiktok_accounts.caption_hashtags_only`).
- Nguồn caption `ai`: lấy hashtag AI sinh; AI lỗi hoặc không có hashtag thì
  dùng ô Hashtag caption. Nguồn `fixed`: dùng ô Hashtag caption.
- Caption chỉ hashtag, không có title và không có hậu tố `(N)` của part.

## Sửa nhận nhầm đăng trùng caption hashtag (2026-12-06)

- Caption chế độ **Chỉ điền hashtag** giống hệt nhau giữa các phần video.
  Guard `_recent_post_matches_caption` thấy caption của phần 1 trên trang nội
  dung và bỏ qua upload phần 2/3, nhưng task vẫn bị chốt `completed` và tăng
  `posts_today`.
- Bỏ hẳn kiểm tra đăng trùng trước upload dựa vào caption; task `completed`/
  `posting` tự bỏ qua theo `upload_tasks`.
- 2026-12-07: bỏ luôn xác nhận sau Post. Xóa `_recent_post_matches_caption`,
  `_post_caption_match_key`, `_has_tiktok_publish_success_text`; sau khi bấm
  Post chỉ chờ tối đa 15 giây bấm hộp thoại xác nhận đăng lần hai nếu có, quy
  tắc "đã bấm Post = đã đăng" áp dụng ngay.

## Prompt AI theo thị trường (2026-12-06)

- `Settings.ai_system_prompts`: map ISO-2 → system prompt, key theo `region`
  của tài khoản (`MX`, `FR`, ...).
- `ProcessHandler._system_prompt_for` chọn prompt: region → `ai_system_prompt`
  chung → `ai_system_prompt` legacy của tài khoản → prompt mặc định.
- UI Cài đặt → Caption: mỗi dòng gồm combobox thị trường + textarea prompt
  (cao 80px), thêm/xoá dòng; dòng có prompt rỗng bị bỏ khi lưu, region trùng
  hoặc không resolve được thì chặn lưu và báo toast.

## Đã hoàn thiện (2026-11-11)

- `UploadHandler._fill_tiktok_caption` giờ gõ đủ description: text/title trước,
  xuống dòng bằng Enter, rồi từng hashtag kèm click suggestion.
- Caption được compose theo từng tài khoản TikTok (`caption_mode`, `caption_text`):
  `fixed` dùng caption cố định, `ai` gọi OpenAI-compatible để sinh caption; lỗi AI
  thì fallback về caption cố định/hashtag.
- Quy tắc chi tiết nằm trong `SPEC_VIDEO_PROCESSING_RULES.md`.
