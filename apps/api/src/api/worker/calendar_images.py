"""Bounded calendar-cover downloads to the configured S3-compatible store."""

import logging
import os
from hashlib import sha256
from pathlib import PurePosixPath
from urllib.parse import urlparse

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from api.integrations.providers.http import client as build_client
from api.integrations.storage import ObjectStorage

logger = logging.getLogger(__name__)
IMAGE_CONTENT_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
COVER_HOSTS = {"anilist": {"s4.anilist.co", "s.anilist.co"}, "mal": {"cdn.myanimelist.net"}}


def image_url(images: object) -> str:
    if not isinstance(images, dict):
        return ""
    for key in ("large", "common", "medium", "grid", "small"):
        value = images.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def allowed_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    allowed = os.environ.get("BANGUMI_IMAGE_ALLOWED_HOSTS", "lain.bgm.tv")
    hosts = {entry.strip().lower() for entry in allowed.split(",")}
    hosts.discard("")
    return any(host == candidate or host.endswith("." + candidate) for candidate in hosts)


def extension(url: str, content_type: str) -> str:
    if content_type in IMAGE_CONTENT_TYPES:
        return IMAGE_CONTENT_TYPES[content_type]
    suffix = PurePosixPath(urlparse(url).path).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".webp"}:
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".jpg"


class CalendarImages:
    def __init__(
        self, *, http: httpx.Client | None = None, storage: ObjectStorage | None = None
    ) -> None:
        self._http = http
        self.storage = storage or ObjectStorage()

    def _download(self, url: str, *, follow_redirects: bool) -> tuple[bytes, str] | None:
        if self._http is None:
            self._http = build_client(base_url=url, headers={"User-Agent": "noshiro-db"})
        maximum = int(os.environ.get("BANGUMI_IMAGE_MAX_BYTES", str(10 * 1024 * 1024)))
        with self._http.stream("GET", url, follow_redirects=follow_redirects) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type and not content_type.startswith("image/"):
                return None
            length = response.headers.get("content-length", "")
            if length.isdigit() and int(length) > maximum:
                return None
            data = bytearray()
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > maximum:
                    return None
                data.extend(chunk)
        return (bytes(data), content_type) if data else None

    def cache_cover(self, subject_id: int, images: object) -> str:
        url = image_url(images)
        if not url or not allowed_url(url):
            return ""
        try:
            downloaded = self._download(url, follow_redirects=True)
            if downloaded is None:
                return ""
            data, content_type = downloaded
            name = f"calendar-covers/{subject_id}{extension(url, content_type)}"
            return self.storage.upload_bytes(name, data, content_type or "image/jpeg")
        except Exception:
            logger.warning(
                "Calendar cover caching failed", extra={"subject_id": subject_id}, exc_info=True
            )
            return ""

    def archive_cover(self, *, provider: str, url: str, previous: str | None) -> str | None:
        try:
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.username or parsed.port not in (None, 443):
                return None
            allowed = (
                allowed_url(url)
                if provider == "bangumi"
                else parsed.hostname in COVER_HOSTS.get(provider, set())
            )
            if not allowed:
                return None
            downloaded = self._download(url, follow_redirects=False)
            if downloaded is None:
                return None
            data, content_type = downloaded
            suffix = IMAGE_CONTENT_TYPES.get(content_type)
            if suffix is None:
                return None
            digest = sha256(data).hexdigest()
            name = f"catalogue-covers/{digest[:2]}/{digest}{suffix}"
            if previous and previous.endswith("/" + name):
                return previous
            return self.storage.upload_bytes(name, data, content_type)
        except (httpx.HTTPError, BotoCoreError, ClientError, ValueError):
            logger.warning("Catalogue cover could not be cached", extra={"provider": provider})
            return None

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None
        self.storage.close()
