import json
import asyncio
import os
import re
import tempfile
import unicodedata
import yt_dlp
from urllib.parse import quote
from fastapi import APIRouter, Request, HTTPException, UploadFile, File
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel
from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.background import BackgroundTask
from backend.services.downloader import DownloadManager
from backend.services.errors import (
    friendly_error,
    ensure_single_video,
    reject_playlist_url,
    UnsupportedContentError,
)
from backend.services.fallbacks import resolve_fallback, FallbackError, has_fallback
from backend.services.url_guard import validate_public_url, UnsafeURLError

router = APIRouter(prefix="/api")
limiter = Limiter(key_func=get_remote_address)
dm = DownloadManager(max_concurrent=2)


class ScanRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    format: str = "mp4"


def sanitize_filename(title):
    # Hanya strip karakter yang ilegal di filesystem + control chars.
    # JANGAN transliterate ke ASCII; UTF-8 filename aman di semua OS modern
    # dan Content-Disposition sudah dukung filename*=UTF-8''.
    name = unicodedata.normalize('NFC', title)
    # Hapus control chars
    name = re.sub(r'[\x00-\x1f\x7f]', '', name)
    # Ganti karakter yang ilegal di Windows/macOS/Linux
    name = re.sub(r'[<>:"/\\|?*]', '_', name)
    # Collapse whitespace
    name = re.sub(r'\s+', ' ', name).strip()
    # Hapus trailing dot/spasi (aneh di Windows)
    name = re.sub(r'[.\s]+$', '', name)
    # Limit panjang (Windows MAX_PATH)
    if len(name) > 200:
        name = name[:200].strip()
    return name if name else "download"


@router.post("/scan")
@limiter.limit("20/minute")
async def scan_url(request: Request, data: ScanRequest):
    url = data.url.strip()
    if not url:
        raise HTTPException(400, "URL tidak boleh kosong")

    try:
        url = validate_public_url(url)
        reject_playlist_url(url)
    except (UnsafeURLError, UnsupportedContentError) as e:
        raise HTTPException(400, str(e)) from e

    def _extract():
        with yt_dlp.YoutubeDL(dm._base_opts()) as ydl:
            return ensure_single_video(ydl.extract_info(url, download=False))

    try:
        # extract_info itu blocking; jalankan di thread agar tidak menahan
        # event loop (SSE progress request lain tetap terlayani).
        info = await asyncio.to_thread(_extract)
    except UnsupportedContentError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        # Platform seperti Instagram/Reddit menolak tanpa cookies. Coba
        # jalur publik sebelum menampilkan error ke user.
        original_msg = friendly_error(e)
        try:
            fallback = await asyncio.to_thread(resolve_fallback, url)
        except FallbackError as fb_err:
            # Kalau jalur publik sudah dicoba dan tetap gagal, pesan
            # "butuh login" dari yt-dlp menyesatkan: masalahnya bukan
            # cookies. Tampilkan alasan fallback saja.
            if has_fallback(url):
                raise HTTPException(400, str(fb_err)) from e
            raise HTTPException(400, f"{original_msg}\n\n{fb_err}") from e
        except Exception:
            raise HTTPException(400, original_msg) from e
        if fallback is None:
            raise HTTPException(400, original_msg) from e
        info = {
            "title": fallback.title,
            "thumbnail": fallback.thumbnail,
            "duration": fallback.duration,
            "_fallback": True,
        }

    title = info.get("title", "Video")
    thumbnail = info.get("thumbnail", "")
    duration = info.get("duration", 0)
    # Durasi 0/None bukan berarti video 0 detik; lebih baik kosongkan
    # daripada UI menampilkan "0:00".
    if duration:
        mins, secs = divmod(int(duration), 60)
        hrs, mins = divmod(mins, 60)
        duration_str = f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"
    else:
        duration_str = ""

    return {
        "title": title,
        "thumbnail": thumbnail,
        "duration": duration_str,
        # Beri tahu UI bahwa link ini butuh jalur fallback, agar pesan
        # "butuh cookies" tidak muncul padahal berhasil.
        "fallback": bool(info.get("_fallback")),
    }


@router.post("/download")
@limiter.limit("10/minute")
async def start_download(request: Request, data: DownloadRequest):
    url = data.url.strip()
    fmt = data.format

    if not url:
        raise HTTPException(400, "URL tidak boleh kosong")
    if fmt not in ("mp3", "mp4"):
        raise HTTPException(400, "Format harus mp3 atau mp4")

    try:
        url = validate_public_url(url)
        reject_playlist_url(url)
    except (UnsafeURLError, UnsupportedContentError) as e:
        raise HTTPException(400, str(e)) from e

    download_id = dm.create_download(url, fmt)
    asyncio.create_task(dm.run_download(download_id))

    return {"download_id": download_id, "message": "Download dimulai"}


MAX_COOKIE_SIZE = 1 * 1024 * 1024  # 1 MB; cookies.txt biasanya <50 KB


@router.post("/cookies")
async def upload_cookies(file: UploadFile = File(...)):
    if not file.filename or not file.filename.endswith(".txt"):
        raise HTTPException(400, "File harus berupa cookies.txt")

    # Validasi ukuran pakai Content-Length header kalau ada
    if file.size is not None and file.size > MAX_COOKIE_SIZE:
        raise HTTPException(413, f"File terlalu besar (max {MAX_COOKIE_SIZE // 1024} KB)")

    ext_dir = os.path.join(tempfile.gettempdir(), "social-downloader")
    os.makedirs(ext_dir, exist_ok=True)
    dest = os.path.join(ext_dir, "cookies.txt")

    # Baca dengan batas ukuran
    content = bytearray()
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        content.extend(chunk)
        if len(content) > MAX_COOKIE_SIZE:
            raise HTTPException(413, f"File terlalu besar (max {MAX_COOKIE_SIZE // 1024} KB)")

    with open(dest, "wb") as f:
        f.write(bytes(content))

    dm.set_cookies(dest)
    return {"message": "Cookies berhasil disimpan"}


@router.delete("/cookies")
async def delete_cookies():
    if not dm.cookies_path:
        return {"message": "Tidak ada cookies untuk dihapus"}

    try:
        os.remove(dm.cookies_path)
    except OSError:
        pass

    dm.cookies_path = None
    return {"message": "Cookies berhasil dihapus"}


@router.get("/cookies/status")
async def cookies_status():
    return {
        "active": dm.cookies_path is not None and os.path.exists(dm.cookies_path)
    }


@router.get("/progress/{download_id}")
async def progress(download_id: str, request: Request):
    state = dm.get_state(download_id)
    if not state:
        raise HTTPException(404, "Download tidak ditemukan")

    async def event_generator():
        while True:
            # Hentikan stream kalau client sudah pergi (tab ditutup / pindah).
            if await request.is_disconnected():
                break

            s = dm.get_state(download_id)
            if not s:
                yield f"data: {json.dumps({'status': 'not_found'})}\n\n"
                break

            data = {
                "status": s["status"],
                "progress": s.get("progress", 0),
                "speed": s.get("speed", ""),
                "eta": s.get("eta", ""),
                "message": s.get("message", ""),
                "title": s.get("title", ""),
                "duration": s.get("duration_str", ""),
                "format": s.get("format", ""),
                "thumbnail": s.get("thumbnail", ""),
            }

            yield f"data: {json.dumps(data)}\n\n"

            if s["status"] in ("complete", "error"):
                break

            await asyncio.sleep(0.5)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.get("/file/{download_id}")
async def get_file(download_id: str):
    # Klaim file secara atomik: hanya satu request yang boleh mengunduh,
    # dan status served langsung ter-set agar tidak dobel.
    state = dm.claim_file(download_id)
    if state is None:
        raise HTTPException(404, "File belum siap atau tidak ditemukan")
    if state is False:
        raise HTTPException(410, "File sudah pernah diunduh dan telah dihapus")

    filepath = state.get("filepath")
    if not filepath or not os.path.exists(filepath):
        dm.pop_state(download_id)
        raise HTTPException(404, "File tidak ditemukan di server")

    title = state.get("title", "download")
    ext = "mp3" if state.get("format") == "mp3" else "mp4"
    media_type = "audio/mpeg" if ext == "mp3" else "video/mp4"

    safe_title = sanitize_filename(title)
    filename = f"{safe_title}.{ext}"
    # filename="..." hanya boleh ASCII (RFC 6266); Starlette meng-encode header
    # sebagai latin-1, jadi karakter seperti ’ (U+2019), emoji, atau CJK di
    # filename="" bikin UnicodeEncodeError -> 500. Nama UTF-8 penuh tetap
    # dikirim lewat filename*=UTF-8'' di bawah.
    ascii_stem = (
        unicodedata.normalize("NFKD", safe_title)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    ascii_stem = re.sub(r'[\\"\r\n]', "_", ascii_stem).strip()
    # Judul yang seluruhnya non-ASCII (mis. CJK/emoji) bisa menyisakan nama
    # kosong atau hanya tanda baca; pakai fallback yang aman.
    if not re.search(r"[A-Za-z0-9]", ascii_stem):
        ascii_stem = "download"
    ascii_filename = f"{ascii_stem}.{ext}"
    encoded_filename = quote(filename, safe="")

    def cleanup():
        dm.delete_file_and_state(download_id)

    return FileResponse(
        path=filepath,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_filename}"; '
                f"filename*=UTF-8''{encoded_filename}"
            )
        },
        background=BackgroundTask(cleanup),
    )
