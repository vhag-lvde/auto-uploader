"""
Configuration loader for standalone 1TamilMV Auto-Bot.
"""

from dataclasses import dataclass, field
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _parse_bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    v = val.strip().lower()
    if v in {"1", "true", "yes", "on", "enable", "enabled"}:
        return True
    if v in {"0", "false", "no", "off", "disable", "disabled"}:
        return False
    return default


def _parse_chat_id(raw: str | None) -> int | str | None:
    if not raw:
        return None
    val = raw.strip()
    if not val:
        return None
    if val.lstrip("-").isdigit():
        return int(val)
    return val


def _parse_chat_id_list(raw: str | None) -> list[int | str]:
    if not raw:
        return []
    out: list[int | str] = []
    for part in raw.split(","):
        parsed = _parse_chat_id(part)
        if parsed is not None:
            out.append(parsed)
    return out


def _parse_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_int(raw: str | None, default: int = 0) -> int:
    if not raw:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


@dataclass
class WatcherConfig:
    api_id: int = 0
    api_hash: str = ""
    bot_token: str = ""
    session_name: str = "tamilmv_autobot"
    session_string: str | None = None
    in_memory: bool = True

    file_channel_id: int | str | None = None
    log_channel_id: int | str | None = None
    admin_ids: list[int | str] = field(default_factory=list)

    tamilmv_base_url: str = "https://www.1tamilmv.fr"
    poll_interval_seconds: int = 300
    max_recent_topics: int = 30
    target_languages: list[str] = field(default_factory=list)
    preferred_qualities: list[str] = field(default_factory=lambda: ["360p", "480p", "720p", "1080p"])
    max_quality: str = "1080p"

    download_dir: Path = Path("downloads")
    workdir: Path = Path("sessions")
    state_file: Path = Path("state/seen_topics.json")
    delete_after_upload: bool = True

    max_telegram_file_mb: int = 2000
    allow_2gb_plus_upload: bool = False
    premium_session_string: str | None = None
    max_premium_file_mb: int = 3950
    premium_client: object | None = field(default=None, repr=False)

    extra_bot_tokens: list[str] = field(default_factory=list)
    extra_session_strings: list[str] = field(default_factory=list)
    upload_clients: list[object] = field(default_factory=list, repr=False)
    premium_clients: list[object] = field(default_factory=list, repr=False)

    topic_workers: int = 2
    download_workers: int = 2
    upload_workers: int = 3

    host: str = "0.0.0.0"
    port: int = 8000

    @property
    def is_configured(self) -> bool:
        return bool(self.api_id and self.api_hash and (self.bot_token or self.session_string))

    @property
    def has_premium_uploader(self) -> bool:
        return bool(self.premium_clients or self.premium_client or self.premium_session_string or self.session_string)

    @property
    def effective_max_file_mb(self) -> int:
        if self.allow_2gb_plus_upload and self.has_premium_uploader:
            return min(max(self.max_telegram_file_mb, self.max_premium_file_mb), 4000)
        if self.max_telegram_file_mb <= 0:
            return 2000
        return min(self.max_telegram_file_mb, 2000)


def load_config() -> WatcherConfig:
    download_dir = Path(os.getenv("DOWNLOAD_DIR", "downloads")).resolve()
    workdir = Path(os.getenv("SESSION_WORKDIR", "sessions")).resolve()
    state_file = Path(os.getenv("STATE_FILE", "state/seen_topics.json")).resolve()

    download_dir.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    state_file.parent.mkdir(parents=True, exist_ok=True)

    return WatcherConfig(
        api_id=_parse_int(os.getenv("API_ID"), 0),
        api_hash=(os.getenv("API_HASH") or "").strip(),
        bot_token=(os.getenv("BOT_TOKEN") or "").strip(),
        session_name=(os.getenv("SESSION_NAME") or "tamilmv_autobot").strip(),
        session_string=(os.getenv("SESSION_STRING") or "").strip() or None,
        in_memory=_parse_bool(os.getenv("IN_MEMORY_SESSION"), True),
        file_channel_id=_parse_chat_id(os.getenv("FILE_CHANNEL_ID")),
        log_channel_id=_parse_chat_id(os.getenv("LOG_CHANNEL_ID")),
        admin_ids=_parse_chat_id_list(os.getenv("ADMIN_IDS")),
        tamilmv_base_url=(os.getenv("TAMILMV_BASE_URL") or "https://www.1tamilmv.fr").strip().rstrip("/"),
        poll_interval_seconds=max(30, _parse_int(os.getenv("POLL_INTERVAL_SECONDS"), 300)),
        max_recent_topics=max(1, _parse_int(os.getenv("MAX_RECENT_TOPICS"), 30)),
        target_languages=[l.strip() for l in _parse_str_list(os.getenv("TARGET_LANGUAGES"))],
        preferred_qualities=[p.lower() for p in _parse_str_list(os.getenv("PREFERRED_QUALITY") or "360p,480p,720p,1080p")],
        max_quality=(os.getenv("MAX_QUALITY") or "1080p").strip().lower(),
        download_dir=download_dir,
        workdir=workdir,
        state_file=state_file,
        delete_after_upload=_parse_bool(os.getenv("DELETE_AFTER_UPLOAD"), True),
        max_telegram_file_mb=_parse_int(os.getenv("MAX_TELEGRAM_FILE_MB"), 2000),
        allow_2gb_plus_upload=_parse_bool(os.getenv("ALLOW_2GB_PLUS_UPLOAD"), False),
        premium_session_string=(os.getenv("PREMIUM_SESSION_STRING") or "").strip() or None,
        max_premium_file_mb=_parse_int(os.getenv("MAX_PREMIUM_FILE_MB"), 3950),
        extra_bot_tokens=_parse_str_list(os.getenv("EXTRA_BOT_TOKENS")),
        extra_session_strings=_parse_str_list(os.getenv("EXTRA_SESSION_STRINGS")),
        topic_workers=max(1, _parse_int(os.getenv("TOPIC_WORKERS"), 2)),
        download_workers=max(1, _parse_int(os.getenv("DOWNLOAD_WORKERS"), 2)),
        upload_workers=max(1, _parse_int(os.getenv("UPLOAD_WORKERS"), 3)),
        host=(os.getenv("HOST") or "0.0.0.0").strip(),
        port=_parse_int(os.getenv("PORT"), 8000),
    )
