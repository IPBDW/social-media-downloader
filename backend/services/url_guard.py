"""Validasi URL agar server tidak dipakai sebagai proxy ke jaringan internal.

yt-dlp menerima URL apa pun dan akan mengambilnya dari sisi server. Tanpa
guard, siapa pun bisa memakai /api/scan atau /api/download untuk mengakses
localhost, layanan internal, atau metadata cloud (SSRF).
"""
import ipaddress
import socket
from urllib.parse import urlsplit

# Host yang jelas tidak boleh diakses.
BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "metadata",
    "metadata.google.internal",
    "instance-data",
}

ALLOWED_SCHEMES = ("http", "https")


class UnsafeURLError(ValueError):
    """URL ditolak karena berpotensi mengakses jaringan internal."""


def _is_public_ip(ip: ipaddress._BaseAddress) -> bool:
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str) -> str:
    """Pastikan URL http(s) dan host-nya mengarah ke IP publik.

    Mengembalikan URL asli kalau aman, melempar UnsafeURLError kalau tidak.
    """
    url = (url or "").strip()
    if not url:
        raise UnsafeURLError("URL tidak boleh kosong")

    parts = urlsplit(url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeURLError("Hanya URL http:// atau https:// yang didukung")

    host = parts.hostname
    if not host:
        raise UnsafeURLError("URL tidak valid")

    host_l = host.lower().rstrip(".")
    if host_l in BLOCKED_HOSTS or host_l.endswith((".local", ".internal")):
        raise UnsafeURLError("URL ke alamat internal tidak diizinkan")

    # Host berupa IP literal: cek langsung tanpa DNS.
    try:
        ip = ipaddress.ip_address(host_l)
    except ValueError:
        ip = None
    if ip is not None:
        if not _is_public_ip(ip):
            raise UnsafeURLError("URL ke alamat internal tidak diizinkan")
        return url

    # Host berupa nama: resolve dan tolak kalau ada hasil ke IP non-publik.
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host_l, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise UnsafeURLError("Domain tidak bisa di-resolve")

    for info in infos:
        try:
            resolved = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if not _is_public_ip(resolved):
            raise UnsafeURLError("URL ke alamat internal tidak diizinkan")

    return url
