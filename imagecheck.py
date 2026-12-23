"""
imagecheck.py — Stage 3 check that a scraped merchant image really opens.

For each hydrated record with a merchant_image_url, fetch it, decode it and
reject it when it is not an image, too small, extreme aspect ratio, or
solid black / blank. Bad URLs are cleared and every record gets
`image_ok` (True only when a usable image remains), so a downstream step
can generate or find an image for the rest.
"""
from __future__ import annotations

import asyncio
import io
import ipaddress
import socket
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import requests
from PIL import Image, ImageStat

__all__ = ["check_image_url", "validate_records"]

_TIMEOUT       = 8
_MAX_BYTES     = 5 * 1024 * 1024
_MAX_REDIRECTS = 3
_MIN_SHORT     = 200    # px; same floor bnfits uses for venue photos
_MAX_ASPECT    = 4.0
_BLACK_MEAN    = 15     # 0-255 luminance
_FLAT_STDDEV   = 6      # near-zero variance = solid colour / blank
_UA = "Mozilla/5.0 (compatible; benefits-ai-crawler image check)"


def _host_is_public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return bool(infos)


def _fetch(url: str, referer: str) -> tuple[Optional[bytes], str]:
    """GET with manual redirects so every hop is re-checked as public http(s)."""
    headers = {"User-Agent": _UA, "Accept": "image/*,*/*;q=0.5"}
    if referer:
        headers["Referer"] = referer
    for _ in range(_MAX_REDIRECTS + 1):
        parts = urlparse(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None, "not an http(s) url"
        if not _host_is_public(parts.hostname):
            return None, "host not public"
        r = requests.get(url, headers=headers, timeout=_TIMEOUT,
                         stream=True, allow_redirects=False)
        try:
            if r.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, r.headers.get("Location", ""))
                continue
            if r.status_code != 200:
                return None, f"http {r.status_code}"
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf.extend(chunk)
                if len(buf) > _MAX_BYTES:
                    return None, "too large"
            return bytes(buf), ""
        finally:
            r.close()
    return None, "too many redirects"


def _judge(data: bytes) -> tuple[bool, str]:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        return False, "not a decodable image"
    w, h = img.size
    if min(w, h) < _MIN_SHORT:
        return False, f"too small ({w}x{h})"
    if max(w, h) / min(w, h) > _MAX_ASPECT:
        return False, f"extreme aspect ({w}x{h})"
    # Composite transparency onto white so an empty PNG does not read as black.
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img)
    gray = img.convert("L").resize((64, 64))
    stat = ImageStat.Stat(gray)
    mean, std = stat.mean[0], stat.stddev[0]
    if mean < _BLACK_MEAN and std < _FLAT_STDDEV * 2:
        return False, "black"
    if std < _FLAT_STDDEV:
        return False, "blank"
    return True, ""


def check_image_url(url: str, referer: str = "") -> tuple[bool, str]:
    """Return (ok, reason). Blocking; call through asyncio.to_thread."""
    if not url:
        return False, "empty"
    try:
        data, err = _fetch(url, referer)
    except Exception as e:
        return False, f"fetch failed ({type(e).__name__})"
    if data is None:
        return False, err
    return _judge(data)


async def validate_records(records: list[dict], *, log_fn: Any = print,
                           max_concurrency: int = 8) -> list[dict]:
    """Set `image_ok` on every record; clear merchant_image_url when it fails
    the check. One fetch per distinct URL. Mutates and returns `records`."""
    sem = asyncio.Semaphore(max_concurrency)
    urls = {(r.get("merchant_image_url") or "").strip() for r in records} - {""}
    verdicts: dict[str, tuple[bool, str]] = {}

    async def run(url: str, referer: str):
        async with sem:
            verdicts[url] = await asyncio.to_thread(check_image_url, url, referer)

    referers: dict[str, str] = {}
    for r in records:
        u = (r.get("merchant_image_url") or "").strip()
        if u:
            referers.setdefault(u, r.get("source_url") or "")
    await asyncio.gather(*(run(u, referers[u]) for u in urls))

    reasons: dict[str, int] = {}
    for r in records:
        u = (r.get("merchant_image_url") or "").strip()
        ok, why = verdicts.get(u, (False, "empty"))
        r["image_ok"] = ok
        if u and not ok:
            r["merchant_image_url"] = ""
            reasons[why.split(" (")[0]] = reasons.get(why.split(" (")[0], 0) + 1
    good = sum(1 for r in records if r["image_ok"])
    log_fn(f"  🖼  Image check — {good}/{len(records)} usable "
           f"({len(urls)} URLs fetched; rejected: {reasons or 'none'})")
    return records
