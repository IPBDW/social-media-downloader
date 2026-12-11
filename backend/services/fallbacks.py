"""Fallback tanpa cookies untuk platform yang memblokir yt-dlp.

yt-dlp butuh cookies untuk Instagram dan Reddit. Keduanya masih menyediakan
jalur publik yang bisa dipakai tanpa login:

- Instagram: halaman embed resmi (ditujukan untuk crawler) berisi JSON dengan
  `video_url` dan metadata post.
- Reddit: beberapa jalur publik (JSON dan feed Atom `/.rss`) berisi link
  `v.redd.it/...`; video/audio-nya dilayani lewat HLS publik yang bisa
  diunduh yt-dlp.

Modul ini hanya dipakai sebagai *fallback*: kalau yt-dlp berhasil, jalur
normal yang dipakai. Semua request memakai User-Agent yang wajar.
"""
import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlsplit

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
# UA crawler dipakai khusus untuk halaman embed Instagram, yang memang
# menyajikan versi SSR lengkap ke crawler.
CRAWLER_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"

REQUEST_TIMEOUT = 25


@dataclass
class MediaInfo:
    """Hasil resolusi fallback, bentuknya mirip hasil yt-dlp."""
    title: str
    media_url: str
    thumbnail: str = ""
    duration: float = 0
    uploader: str = ""
    extra: dict = field(default_factory=dict)


class FallbackError(Exception):
    """Fallback tidak menemukan media."""


def _http_get(url, ua=BROWSER_UA, accept=None):
    headers = {"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        return resp.read().decode("utf-8", "replace")


def _json_unescape(value):
    value = value.replace("\\\\/", "/").replace("\\/", "/")
    value = value.replace("\\\\u0026", "&").replace("\\u0026", "&")
    value = value.replace('\\\\"', '"').replace('\\"', '"')
    value = value.replace("\\\\n", "\n").replace("\\n", "\n")
    value = value.replace("\\\\t", "\t").replace("\\t", "\t")
    value = value.replace("\\\\r", " ").replace("\\r", " ")
    return value


def _xml_unescape(value):
    """Unescape entitas XML yang umum di feed RSS Reddit."""
    return (
        value.replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#32;", " ")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )


def _embedded_field(html, name):
    """Ambil field string dari JSON yang di-escape di dalam HTML embed.

    Halaman embed Instagram menyimpan payload sebagai JSON ganda-escape,
    jadi pola `\\"name\\":\\"value\\"` yang dicari.
    """
    m = re.search(
        r'\\"' + re.escape(name) + r'\\":\\"((?:[^"\\]|\\.)*?)\\"',
        html,
    )
    return _json_unescape(m.group(1)) if m else None


IG_URL_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/(p|reel|reels|tv)/([A-Za-z0-9_-]+)",
    re.I,
)
IG_KIND_MAP = {"p": "p", "reel": "reel", "reels": "reel", "tv": "tv"}


def resolve_instagram(url):
    """Ambil video Instagram lewat halaman embed publik."""
    m = IG_URL_RE.search(url)
    if not m:
        raise FallbackError("Link Instagram tidak dikenali")
    kind = IG_KIND_MAP[m.group(1).lower()]
    shortcode = m.group(2)

    last_err = None
    for path in (f"/{kind}/{shortcode}/embed/captioned/", f"/{kind}/{shortcode}/embed/"):
        try:
            html = _http_get(
                "https://www.instagram.com" + path, ua=CRAWLER_UA
            )
        except (urllib.error.URLError, OSError) as e:
            last_err = e
            continue

        video_url = _embedded_field(html, "video_url")
        if not video_url:
            continue

        thumbnail = _embedded_field(html, "display_url") or ""
        username = _embedded_field(html, "username") or ""

        duration = 0.0
        m_dur = re.search(r'\\"video_duration\\":([0-9.]+)', html)
        if m_dur:
            duration = float(m_dur.group(1))

        title = f"Instagram {kind} by {username}" if username else f"Instagram {kind}"

        # Caption post kalau ada, dipakai sebagai judul file.
        m_cap = re.search(
            r'\\"edge_media_to_caption\\":\{\\"edges\\":\[\{\\"node\\":'
            r'\{\\"text\\":\\"((?:[^"\\]|\\.)*?)\\"',
            html,
        )
        if m_cap:
            caption = _json_unescape(m_cap.group(1)).strip()
            if caption:
                title = caption.splitlines()[0][:150]

        return MediaInfo(
            title=title,
            media_url=video_url,
            thumbnail=thumbnail,
            duration=duration,
            uploader=username,
        )

    if last_err:
        raise FallbackError(f"Instagram tidak bisa diakses: {last_err}")
    raise FallbackError(
        "Video Instagram tidak ditemukan. Post mungkin foto, privat, "
        "atau sedang dibatasi."
    )


REDDIT_URL_RE = re.compile(
    r"https?://(?:www\.|old\.|np\.|m\.)?reddit\.com/(?:r/[^/]+/)?comments/([a-z0-9]+)",
    re.I,
)
REDDIT_SHARE_RE = re.compile(
    r"https?://(?:www\.)?reddit\.com/(?:r/[^/]+/)?s/([A-Za-z0-9]+)", re.I
)
VREDDIT_RE = re.compile(r"https?://v\.redd\.it/([A-Za-z0-9]+)", re.I)


REDDIT_BLOCK_MESSAGE = (
    "Reddit memblokir akses dari server ini (HTTP 403/429). "
    "Upload cookies.txt lewat menu Cookie Auth, atau coba dari jaringan lain."
)


def _reddit_json(post_url):
    # Endpoint JSON kanonis memakai post id, bukan path lengkap.
    m = REDDIT_URL_RE.search(post_url)
    if m:
        target = f"https://www.reddit.com/comments/{m.group(1)}.json"
    else:
        target = post_url.split("?")[0].rstrip("/") + ".json"
    return _http_get(
        target,
        ua=BROWSER_UA,
        accept="application/json,text/plain,*/*",
    )


def _reddit_rss(post_url, host):
    base = post_url.split("?")[0].rstrip("/")
    path = urlsplit(base).path
    return _http_get(
        f"https://{host}" + path + "/.rss?limit=1",
        ua=BROWSER_UA,
        accept="application/rss+xml,application/atom+xml,text/xml,*/*",
    )


# Jalur publik Reddit, dicoba berurutan sampai ada yang memberi video id.
REDDIT_PATHS = (
    ("json", lambda post_url: _reddit_json(post_url)),
    ("rss-www", lambda post_url: _reddit_rss(post_url, "www.reddit.com")),
    ("rss", lambda post_url: _reddit_rss(post_url, "rss.reddit.com")),
)


def _reddit_json_fields(payload):
    """(title, video_id, thumbnail) dari JSON listing post Reddit."""
    data = json.loads(payload)
    post = data[0]["data"]["children"][0]["data"]

    thumbnail = post.get("thumbnail") or ""
    if not thumbnail.startswith("http"):
        thumbnail = ""

    media = (post.get("secure_media") or {}).get("reddit_video") or {}
    candidates = (
        media.get("hls_url") or "",
        media.get("dash_url") or "",
        post.get("url_overridden_by_dest") or "",
        post.get("url") or "",
    )
    video_id = None
    for candidate in candidates:
        m = VREDDIT_RE.search(candidate)
        if m:
            video_id = m.group(1)
            break
    return post.get("title") or "", video_id, thumbnail


def _reddit_rss_fields(rss):
    """(title, video_id, thumbnail) dari feed Atom Reddit."""
    m_video = re.search(r"https://v\.redd\.it/([A-Za-z0-9]+)", rss)
    video_id = m_video.group(1) if m_video else None
    # v.redd.it/<id>/Thumbnail.jpg selalu 403; thumbnail asli ada di
    # tag <media:thumbnail> feed (external-preview.redd.it).
    m_thumb = re.search(r'<media:thumbnail url="([^"]+)"', rss)
    thumbnail = _xml_unescape(m_thumb.group(1)) if m_thumb else ""
    return _reddit_title(rss), video_id, thumbnail


def _reddit_post_info(post_url):
    """Coba tiap jalur publik Reddit; pakai yang pertama punya v.redd.it."""
    failures = []
    blocked = False
    for name, fetch in REDDIT_PATHS:
        try:
            body = fetch(post_url)
        except urllib.error.HTTPError as e:
            blocked = blocked or e.code in (403, 429)
            failures.append(f"{name}: HTTP {e.code}")
            continue
        except (urllib.error.URLError, OSError) as e:
            failures.append(f"{name}: {e}")
            continue

        try:
            if name == "json":
                title, video_id, thumbnail = _reddit_json_fields(body)
            else:
                title, video_id, thumbnail = _reddit_rss_fields(body)
        except (ValueError, KeyError, IndexError, TypeError):
            failures.append(f"{name}: respons bukan data post")
            continue

        if video_id:
            return video_id, title, thumbnail
        failures.append(f"{name}: tidak ada v.redd.it")

    if blocked:
        raise FallbackError(REDDIT_BLOCK_MESSAGE)
    raise FallbackError(
        "Post Reddit ini tidak berisi video v.redd.it. "
        "Mungkin video dari situs lain atau berupa gambar. "
        f"(detail: {'; '.join(failures)})"
    )


def _reddit_title(rss):
    m = re.search(r"<entry>.*?<title>(.*?)</title>", rss, re.S)
    if not m:
        m = re.search(r"<title>(.*?)</title>", rss, re.S)
    if not m:
        return ""
    title = m.group(1)
    title = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", title, flags=re.S)
    title = re.sub(r"<[^>]+>", "", title)
    # Judul RSS biasanya berakhiran " : subreddit".
    return title.rsplit(" : ", 1)[0].strip()


def resolve_reddit(url):
    """Ambil video Reddit lewat jalur publik (JSON/RSS) + HLS v.redd.it."""
    if VREDDIT_RE.search(url):
        video_id = VREDDIT_RE.search(url).group(1)
        post_url = None
    else:
        m = REDDIT_URL_RE.search(url) or REDDIT_SHARE_RE.search(url)
        if not m:
            raise FallbackError("Link Reddit tidak dikenali")
        post_url = url.split("?")[0]
        video_id = None

    title = ""
    thumbnail = ""

    if video_id is None:
        video_id, title, thumbnail = _reddit_post_info(post_url)

    media_url = f"https://v.redd.it/{video_id}/HLSPlaylist.m3u8"

    # Ambil durasi dari manifest DASH (file kecil, ~2 KB). Kalau gagal,
    # biarkan 0; UI akan menampilkan 0:00 dan itu tidak fatal.
    duration = 0.0
    try:
        mpd = _http_get(f"https://v.redd.it/{video_id}/DASHPlaylist.mpd")
        m_dur = re.search(r'mediaPresentationDuration="PT([0-9.]+)S"', mpd)
        if m_dur:
            duration = float(m_dur.group(1))
    except Exception:
        pass

    return MediaInfo(
        title=title or "Reddit video",
        media_url=media_url,
        thumbnail=thumbnail,
        duration=duration,
    )


FALLBACKS = (
    (IG_URL_RE, resolve_instagram),
    (REDDIT_URL_RE, resolve_reddit),
    (REDDIT_SHARE_RE, resolve_reddit),
    (VREDDIT_RE, resolve_reddit),
)


def has_fallback(url):
    """True kalau platform URL ini punya jalur publik tanpa cookies."""
    return any(pattern.search(url) for pattern, _ in FALLBACKS)

# Cache hasil resolusi. Scan dan download memakai URL yang sama, jadi tanpa
# cache Reddit akan dihubungi dua kali dan cepat kena rate limit (429).
_CACHE_TTL = 300  # detik
_cache = {}
_cache_lock = threading.Lock()


def _cache_key(url):
    return url.split("?")[0].rstrip("/").lower()


def resolve_fallback(url):
    """Coba semua fallback yang cocok. None kalau tidak ada yang berlaku."""
    key = _cache_key(url)
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]

    for pattern, resolver in FALLBACKS:
        if pattern.search(url):
            result = resolver(url)
            with _cache_lock:
                _cache[key] = (now, result)
                # Buang entri lama supaya cache tidak tumbuh tanpa batas.
                if len(_cache) > 256:
                    for k in [k for k, (ts, _) in _cache.items() if now - ts > _CACHE_TTL]:
                        _cache.pop(k, None)
            return result
    return None
