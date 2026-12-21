"""Unified configuration module for local-Spotify project.

Loads environment variables from .env file and provides type-safe access
to configuration values with sensible defaults.
"""

import ipaddress
import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the adder directory. ADDER_ENV_FILE points elsewhere: the tests
# must not pick up the owner's library, ports and keys (tests/conftest.py).
_dotenv_path = Path(os.environ.get("ADDER_ENV_FILE") or Path(__file__).parent / ".env")
load_dotenv(_dotenv_path)

# Configuration values with defaults


def _positive_int(name: str, default: str) -> int:
    value = int(os.environ.get(name, default))
    if value <= 0:
        raise RuntimeError(f"{name} must be greater than zero")
    return value


def _nonnegative_int(name: str, default: str) -> int:
    value = int(os.environ.get(name, default))
    if value < 0:
        raise RuntimeError(f"{name} must not be negative")
    return value


def _positive_float(name: str, default: str) -> float:
    value = float(os.environ.get(name, default))
    if value <= 0:
        raise RuntimeError(f"{name} must be greater than zero")
    return value


# Empty is unset, as in install.sh: Path("") would be the working directory.
LIBRARY = Path(os.environ.get("LIBRARY_PATH") or Path.home() / "Music" / "Normalized Library")

PORT = _positive_int("PORT", "8787")

HOST = os.environ.get("HOST", "0.0.0.0")

# Кому служба вообще отвечает (решение 02.12.2026: «слушать только через
# Tailscale»). Слушает она все адреса — tailscale serve приходит с 127.0.0.1,
# а ноутбук и телефон ходят на адрес tailnet напрямую, — поэтому домашнюю сеть
# отсекает этот список, а не файрвол. «*» — пускать всех; пусто — как не задано.
# Неверная запись роняет службу при старте (лучше, чем жить и отвечать 500).
_DEFAULT_NETS = "127.0.0.0/8,::1/128,100.64.0.0/10,fd7a:115c:a1e0::/48"


def parse_nets(text: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network] | None:
    """ALLOWED_NETS как сети; None — пускать всех. Неверная запись — ValueError."""
    text = text.strip() or _DEFAULT_NETS
    if text == "*":
        return None
    nets = [ipaddress.ip_network(p.strip(), strict=False) for p in text.split(",") if p.strip()]
    if not nets:
        raise ValueError(f"ALLOWED_NETS: ни одной сети в {text!r}")
    return nets


ALLOWED_NETWORKS = parse_nets(os.environ.get("ALLOWED_NETS", ""))

MAX_WORKERS = _positive_int("MAX_WORKERS", "2")

DELAY_BETWEEN_TRACKS = _positive_float("DELAY_BETWEEN_TRACKS", "1.1")

# Queue and request limits (Problem #9)
MAX_LINKS_PER_REQUEST = _positive_int("MAX_LINKS_PER_REQUEST", "100")
MAX_QUEUE_SIZE = _positive_int("MAX_QUEUE_SIZE", "5000")

# Metadata settings (Problems #12, #13)
PRESERVE_FEAT_ARTISTS = os.environ.get("PRESERVE_FEAT_ARTISTS", "true").lower() == "true"

# API Authentication (Problem #19)
# The API is reachable from the LAN, so an empty token must fail closed.
# The placeholder from .env.example is public, so it is as good as no token.
# Пользовательская служба проверки «слышно ли слово» после замены по ссылке
# (п. 29 ревью 20.12). Пусто — не запускать: стенды и тесты свою не заводят.
EAR_UNIT = os.environ.get("EAR_UNIT", "").strip()

PLACEHOLDER_API_TOKEN = "CHANGE_ME_TO_A_LONG_RANDOM_SECRET"
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
if not API_TOKEN or API_TOKEN == PLACEHOLDER_API_TOKEN:
    raise RuntimeError(
        "API_TOKEN is required. Set a strong random token in adder/.env "
        "or the systemd environment before starting local-Spotify. Generate one with: "
        "python -c 'import secrets; print(secrets.token_urlsafe(32))'"
    )

# Retry settings (Problem #23)
MAX_RETRIES = _nonnegative_int("MAX_RETRIES", "3")
RETRY_BACKOFF_BASE = _positive_float("RETRY_BACKOFF_BASE", "2.0")
# After YouTube answers 429 / "try again later", seconds to wait per attempt
# (60, 120, ...), during which no yt-dlp call starts at all. A 2-4 second
# backoff only extends the ban.
RATE_LIMIT_BACKOFF = _positive_float("RATE_LIMIT_BACKOFF", "60")

# Longest video accepted, in minutes; 0 means no limit. A ten-hour mix would
# otherwise hold a worker until the download timeout, three times over.
MAX_DURATION_MINUTES = _nonnegative_int("MAX_DURATION_MINUTES", "30")

# Pop-up notifications on this machine's desktop: tracks added, downloads that
# failed, a yt-dlp update rolled back. Needs notify-send (libnotify-bin).
DESKTOP_NOTIFICATIONS = os.environ.get("DESKTOP_NOTIFICATIONS", "true").strip().lower() != "false"

# New releases of library artists go to the download queue on their own.
# Off by default: the library must not grow without being asked.
NEW_RELEASES_AUTO = os.environ.get("NEW_RELEASES_AUTO", "false").strip().lower() == "true"

# ListenBrainz user token (https://listenbrainz.org/settings/). Empty: listens
# from the web player are not sent anywhere.
LISTENBRAINZ_TOKEN = os.environ.get("LISTENBRAINZ_TOKEN", "").strip()

# Graceful shutdown timeout (Problem #22)
SHUTDOWN_TIMEOUT = _positive_int("SHUTDOWN_TIMEOUT", "30")

# Disk space check (Problem #30)
MIN_FREE_SPACE_MB = _positive_int("MIN_FREE_SPACE_MB", "2048")

# Temporary file TTL in hours (Problem #29)
TMP_TTL_HOURS = _positive_int("TMP_TTL_HOURS", "24")

# yt-dlp cookie source (optional).
# YouTube sometimes demands proof that a request is not a bot, and refuses the
# download outright. Passing a logged-in browser's cookies satisfies that check.
# Format is yt-dlp's own: "firefox", "chrome", or "firefox:/path/to/profile"
# (needed here because this machine keeps Firefox profiles under ~/.config).
# Empty means no cookies, which is the right default for anyone not hitting it.
COOKIES_FROM_BROWSER = os.environ.get("COOKIES_FROM_BROWSER", "").strip()

# Playlist cover uploads. 8 MB clears a phone photo comfortably.
MAX_COVER_BYTES = _positive_int("MAX_COVER_BYTES", str(8 * 1024 * 1024))

# How long the play journal is kept. A year plus a margin, so a year-on-year
# comparison still has both ends.
PLAY_HISTORY_DAYS = _positive_int("PLAY_HISTORY_DAYS", "400")
