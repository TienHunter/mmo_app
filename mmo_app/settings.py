from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path


DEFAULT_GPM_API_URL = "http://127.0.0.1:9495/api/v1"
LEGACY_GPM_API_URLS = {
    "http://127.0.0.1:19995/api/v3",
    "http://localhost:19995/api/v3",
}


def app_data_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "MMOApp"


def bundled_path(*parts: str) -> Path:
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return root.joinpath(*parts)


@dataclass(slots=True)
class Settings:
    data_dir: str = field(default_factory=lambda: str(app_data_dir()))
    download_dir: str = field(default_factory=lambda: str(Path.home() / "Videos" / "MMOApp" / "downloads"))
    output_dir: str = field(default_factory=lambda: str(Path.home() / "Videos" / "MMOApp" / "processed"))
    channel_ids: list[str] = field(default_factory=list)
    youtube_channel_urls: list[str] = field(default_factory=list)
    public_domain: str = ""
    cloudflare_quick_tunnel: bool = False
    quick_tunnel_url: str = ""
    webhook_host: str = "127.0.0.1"
    webhook_port: int = 8000
    webhook_random_port: bool = False
    websub_renew_interval_seconds: int = 3600
    subscription_lease_seconds: int = 864000
    worker_poll_seconds: int = 3
    failed_job_policy: str = "retry"
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    segment_seconds: int = 60
    split_enabled: bool = True
    split_threshold_seconds: list[int] = field(
        default_factory=lambda: [300, 480, 900, 1080])
    split_average_seconds_by_parts: list[int] = field(
        default_factory=lambda: [0, 0, 0, 0])
    use_vpn_for_youtube: bool = False
    youtube_cookies_path: str = ""
    youtube_notification_watch: bool = True
    download_quality: str = "best"
    ytdlp_update_mode: str = "off"
    cloudflared_update_mode: str = "off"
    output_aspect_ratio: str = "original"
    overlay_text_enabled: bool = False
    overlay_font_path: str = ""
    overlay_font_color: str = "white"
    overlay_font_size: int = 56
    video_zoom_percent: int = 100
    video_speed: float = 1.0
    video_encoder: str = "cpu"
    source_orientation_filter: str = "both"
    video_background_path: str = ""
    tiktok_publish_enabled: bool = False
    tiktok_cdp_url: str = ""
    gpm_api_url: str = DEFAULT_GPM_API_URL
    gpm_exe_path: str = r"C:\Users\KATANA\AppData\Local\Programs\GPMLogin\GPMLogin.exe"
    gpm_reclaim_profile_in_use: bool = True
    max_download_workers: int = 2
    max_process_workers: int = 1
    max_upload_workers: int = 1
    notification_bell_seconds: int = 15
    caption_include_title: bool = False
    caption_include_hashtags: bool = True
    hashtag_source: str = "fixed"
    caption_mode: str = "fixed"
    caption_text: str = ""
    ai_api_url: str = ""
    ai_api_key: str = ""
    ai_model: str = ""
    ai_system_prompt: str = ""
    ai_system_prompts: dict[str, str] = field(default_factory=dict)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_enabled_at: str = ""

    @property
    def database_path(self) -> Path:
        return Path(self.data_dir) / "mmo_app.db"

    @property
    def websub_public_domain(self) -> str:
        if self.cloudflare_quick_tunnel:
            return self.quick_tunnel_url.strip().rstrip("/")
        return self.public_domain.strip().rstrip("/")

    @property
    def log_dir(self) -> Path:
        return Path(self.data_dir) / "logs"

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or app_data_dir() / "settings.json"
        if not path.exists():
            value = cls()
            value.save(path)
            return value
        raw = json.loads(path.read_text(encoding="utf-8"))
        allowed = cls.__dataclass_fields__.keys()
        value = cls(**{key: raw[key] for key in allowed if key in raw})
        if "ytdlp_update_mode" not in raw and "cloudflared_update_mode" not in raw:
            legacy_auto = bool(raw.get("auto_update_binaries"))
            legacy_check = bool(raw.get("check_binary_updates"))
            legacy_mode = "auto" if legacy_auto else ("check" if legacy_check else "off")
            value.ytdlp_update_mode = legacy_mode
            value.cloudflared_update_mode = legacy_mode
        if value.gpm_api_url.strip().rstrip("/") in LEGACY_GPM_API_URLS:
            value.gpm_api_url = DEFAULT_GPM_API_URL
        value.ensure_dirs()
        return value

    def save(self, path: Path | None = None) -> Path:
        path = path or Path(self.data_dir) / "settings.json"
        self.ensure_dirs()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
        return path

    def ensure_dirs(self) -> None:
        for path in (Path(self.data_dir), Path(self.download_dir), Path(self.output_dir), self.log_dir):
            path.mkdir(parents=True, exist_ok=True)

    def media_binary(self, name: str) -> str:
        configured = self.ffmpeg_path if name == "ffmpeg" else self.ffprobe_path
        if configured:
            return configured
        bundled = bundled_path("tools", "ffmpeg", "bin", f"{name}.exe")
        return str(bundled) if bundled.exists() else name
