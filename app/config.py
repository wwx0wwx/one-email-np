"""Runtime configuration: environment variables, optionally loaded from an env file."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file(Path(os.environ.get("KMAIL_ENV_FILE", str(ROOT / ".env"))))


def _str(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self) -> None:
        # site
        self.domain = _str("KMAIL_DOMAIN", "example.com")
        self.site_origin = _str("KMAIL_SITE_ORIGIN", "https://mail." + self.domain).rstrip("/")
        self.site_title = _str("KMAIL_SITE_TITLE", "One Mail")
        self.abuse_email = _str("KMAIL_ABUSE_EMAIL", "abuse@" + self.domain)

        # storage
        self.data_dir = Path(_str("KMAIL_DATA_DIR", str(ROOT / "data")))
        self.db_path = Path(_str("KMAIL_DB_PATH", str(self.data_dir / "app.db")))

        # inbound mailbox that receives everything (catch-all target)
        self.imap_host = _str("KMAIL_IMAP_HOST", "m-imap.easymailcontrol.com")
        self.imap_port = _int("KMAIL_IMAP_PORT", 993)
        self.imap_user = _str("KMAIL_IMAP_USER", "")
        self.imap_password = _str("KMAIL_IMAP_PASSWORD", "")
        self.imap_folders = [f for f in _str("KMAIL_IMAP_FOLDERS", "INBOX,INBOX.spam").split(",") if f]

        # outbound (forwards and confirmation mails), sent as the same mailbox
        self.smtp_host = _str("KMAIL_SMTP_HOST", "m-smtp.easymailcontrol.com")
        self.smtp_port = _int("KMAIL_SMTP_PORT", 587)
        self.smtp_user = _str("KMAIL_SMTP_USER", self.imap_user)
        self.smtp_password = _str("KMAIL_SMTP_PASSWORD", self.imap_password)

        # mail panel: every issued address gets a forwarder to the mailbox above
        self.panel_url = _str("KMAIL_PANEL_URL", "https://mercury.easymailcontrol.com:2222")
        self.panel_user = _str("KMAIL_PANEL_USER", "")
        self.panel_password = _str("KMAIL_PANEL_PASSWORD", "")

        # admin page, protected by this token as the password (user name is "admin")
        self.admin_token = _str("KMAIL_ADMIN_TOKEN", "")

        # mailbox names
        self.name_len = _int("KMAIL_NAME_LEN", 9)
        self.name_alphabet = _str("KMAIL_NAME_ALPHABET", "abcdefghijklmnopqrstuvwxyz0123456789")

        # retention, in days
        self.retention_days = _int("KMAIL_RETENTION_DAYS", 7)
        self.unrouted_retention_days = _int("KMAIL_UNROUTED_RETENTION_DAYS", 7)
        self.bind_token_ttl_hours = _int("KMAIL_BIND_TOKEN_TTL_HOURS", 24)

        # forwarding limits: the mail provider allows 450 sends per mailbox per day
        self.forward_daily_cap = _int("KMAIL_FORWARD_DAILY_CAP", 400)
        self.forward_per_binding_cap = _int("KMAIL_FORWARD_PER_BINDING_CAP", 100)
        self.forward_max_mb = _int("KMAIL_FORWARD_MAX_MB", 20)

        # rate limits per IP
        self.rate_gen_per_hour = _int("KMAIL_RATE_GEN_PER_HOUR", 20)
        self.rate_bind_per_hour = _int("KMAIL_RATE_BIND_PER_HOUR", 5)

        # collector timing
        self.idle_timeout_sec = _int("KMAIL_IDLE_TIMEOUT_SEC", 1200)
        self.spam_poll_sec = _int("KMAIL_SPAM_POLL_SEC", 60)
        self.ingest_existing = _bool("KMAIL_INGEST_EXISTING", False)

        # set to 1 when running behind nginx, so the client IP comes from X-Real-IP
        self.trust_proxy = _bool("KMAIL_TRUST_PROXY", False)

        self.page_size = _int("KMAIL_PAGE_SIZE", 50)

        # times on the pages are shown in this offset from UTC
        self.tz_offset_hours = _int("KMAIL_TZ_OFFSET_HOURS", 8)
