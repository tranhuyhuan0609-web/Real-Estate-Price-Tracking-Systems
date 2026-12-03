"""Decide from the source site whether a listing page still exists."""

import logging
import re
from urllib.parse import urlsplit

import httpx

from real_estate_price_tracking_systems.application.ports.listing_verifier import Liveness

logger = logging.getLogger(__name__)

# Portals answer 200 with an apology page instead of a 404, so the text matters too.
_GONE_MARKERS = re.compile(
    r"(tin\s*(rao|đăng)?\s*(này\s*)?(đã\s*(hết hạn|bị gỡ|bị xóa|bị xoá|ngừng)|không\s*còn|không\s*tồn tại)"
    r"|không\s*tìm\s*thấy\s*(trang|tin)"
    r"|trang\s*(bạn\s*)?(tìm|yêu cầu)\s*(kiếm\s*)?không\s*(tồn tại|tìm thấy)"
    r"|listing\s*(is\s*)?(no longer|not)\s*(available|found)"
    r"|page not found)",
    re.IGNORECASE,
)
_BLOCKED = {401, 403, 429, 451}
MAX_BODY_CHARS = 60_000  # the notice is near the top of the page, not in the footer


def _identity(url: str) -> str:
    """What identifies the listing in its URL: its numeric id, else its last path segment.

    A site may redirect an id-only link to the canonical slug URL, so comparing whole slugs would
    call a live listing gone; the id survives that.
    """
    path = urlsplit(url).path
    ids = re.findall(r"\d{5,}", path)
    if ids:
        return str(max(ids, key=len))
    return path.rstrip("/").rsplit("/", 1)[-1].lower()


class HttpListingVerifier:
    """GET the listing URL and read the answer.

    * 404 / 410: gone.
    * Redirected somewhere that no longer contains the listing's own id (a section page or the
      home page): gone.
    * 200 whose text says the ad is expired or removed: gone.
    * 401 / 403 / 429 / 451 / 5xx, a timeout or a network error: unknown. A block is not evidence
      of removal, and treating it as one would expire live listings exactly when the site is
      defending itself.
    * Any other page: alive.
    """

    def __init__(
        self,
        *,
        timeout_sec: float = 15.0,
        user_agent: str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RealEstateBot/1.0",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout_sec,
            follow_redirects=True,
            headers={"User-Agent": user_agent},
            transport=transport,
        )

    async def check(self, url: str) -> Liveness:
        try:
            response = await self._client.get(url)
        except httpx.HTTPError as exc:
            logger.info("Could not verify %s: %s", url, type(exc).__name__)
            return Liveness.UNKNOWN

        status = response.status_code
        if status in (404, 410):
            return Liveness.GONE
        if status in _BLOCKED or status >= 500:
            return Liveness.UNKNOWN
        if status >= 400:
            return Liveness.UNKNOWN  # an unusual 4xx: do not guess

        identity = _identity(url)
        if str(response.url) != url and identity and identity not in str(response.url).lower():
            return Liveness.GONE  # bounced to a listing index or the home page
        if _GONE_MARKERS.search(response.text[:MAX_BODY_CHARS]):
            return Liveness.GONE
        return Liveness.ALIVE

    async def close(self) -> None:
        await self._client.aclose()
