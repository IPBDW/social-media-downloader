"""Pesan error yt-dlp yang ramah untuk ditampilkan di UI."""

import re
from urllib.parse import urlsplit, parse_qs

LOGIN_HINTS = (
    "login",
    "log in",
    "logged-in",
    "authentication",
    "cookies",
    "rate-limit",
    "rate limit",
    "sign in",
    "private",
)

MAX_MESSAGE_LEN = 300


class UnsupportedContentError(ValueError):
    """Konten bukan satu video (mis. playlist/channel)."""


# Pola URL yang jelas menunjuk ke kumpulan video, bukan satu video.
# Catatan: /@user/video/123 (TikTok) bukan channel, jadi pola channel harus
# menuntut akhir path atau sub-tab khusus channel.
CHANNEL_SUBPATHS = r"(?:videos|shorts|streams|playlists|featured|about)?/?"
PLAYLIST_PATTERNS = (
    re.compile(r"/playlist\b", re.I),
    re.compile(r"/(?:channel|user|c)/[\w.-]+(?:/" + CHANNEL_SUBPATHS + r")?$", re.I),
    re.compile(r"/@[\w.-]+/?" + CHANNEL_SUBPATHS + r"$", re.I),
    re.compile(r"/sets?/", re.I),
)


def reject_playlist_url(url: str) -> None:
    """Tolak URL playlist/channel lebih awal dengan pesan yang jelas.

    Tanpa ini, yt-dlp mencoba memperlakukan playlist sebagai satu video dan
    gagal dengan pesan membingungkan ("This video is not available").

    Catatan: link video yang menyertakan ?list=... (video dibuka dari dalam
    playlist) tetap diizinkan; noplaylist=True memastikan hanya videonya
    yang diunduh.
    """
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    has_video_id = any(k in query for k in ("v", "video_id", "story_fbid"))

    if any(p.search(url) for p in PLAYLIST_PATTERNS):
        raise UnsupportedContentError(
            "Link playlist/channel tidak didukung. Tempel link satu video saja."
        )

    if "list" in query and not has_video_id:
        raise UnsupportedContentError(
            "Link playlist/channel tidak didukung. Tempel link satu video saja."
        )


def ensure_single_video(info):
    """Tolak playlist/channel: UI hanya menangani satu video."""
    if not isinstance(info, dict):
        return info
    if info.get("_type") in ("playlist", "multi_video") or info.get("entries") is not None:
        raise UnsupportedContentError(
            "Link playlist/channel tidak didukung. "
            "Tempel link satu video saja."
        )
    return info


def friendly_error(exc) -> str:
    """Ringkas pesan yt-dlp jadi satu baris + tips cookies bila relevan."""
    msg = str(exc).strip()
    if msg.startswith("ERROR: "):
        msg = msg[7:]
    if not msg:
        return "Gagal memproses URL"

    lowered = msg.lower()
    hint = None
    if any(k in lowered for k in LOGIN_HINTS):
        hint = (
            "Platform ini butuh login. Upload cookies.txt lewat menu "
            "'Cookie Auth' di atas, lalu coba lagi."
        )

    first_line = msg.splitlines()[0].strip()
    if len(first_line) > MAX_MESSAGE_LEN:
        first_line = first_line[: MAX_MESSAGE_LEN - 3].rstrip() + "..."

    return f"{first_line}\n\nTips: {hint}" if hint else first_line
