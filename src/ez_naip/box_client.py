"""Unauthenticated access to the NRCS NAIP Box share.

The Box web app's vanity URL pages embed each folder listing as JSON
(``Box.postStreamData``) in the HTML, so no API token is needed. Downloads go
through the public shared-file endpoint. Both are undocumented web-app
internals -- all parsing lives here so a format change breaks in one place
with a clear error.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT_FOLDER_ID = 17936490251
FOLDER_URL = "https://nrcs.app.box.com/v/naip/folder/{folder_id}?page={page}"
DOWNLOAD_URL = (
    "https://nrcs.app.box.com/index.php"
    "?rm=box_download_shared_file&vanity_name=naip&file_id=f_{file_id}"
)
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) ez-naip/0.1"
SHARED_FOLDER_KEY = "/app-api/enduserapp/shared-folder"

_STREAM_DATA_RE = re.compile(
    r"Box\.postStreamData\s*=\s*(\{.*?\})\s*;\s*</script>", re.S
)

CATALOG_TTL_SECONDS = 7 * 24 * 3600
_POLITENESS_DELAY = 0.15
_MAX_ATTEMPTS = 3


class BoxError(Exception):
    """Base error for Box access problems."""


class BoxPageFormatError(BoxError):
    """The Box page no longer matches the expected embedded-JSON format."""


@dataclass(frozen=True)
class BoxItem:
    type: str  # "file" | "folder"
    id: str
    name: str
    size: int | None  # bytes; None for folders
    updated: str | None  # ISO 8601 UTC; None if absent

    @property
    def is_folder(self) -> bool:
        return self.type == "folder"


def parse_stream_data(html: str) -> dict:
    """Extract the shared-folder payload from a Box vanity page."""
    match = _STREAM_DATA_RE.search(html)
    if match is None:
        raise BoxPageFormatError(
            "Could not find Box.postStreamData in the page. Box may have changed "
            "their page format; ez-naip needs an update."
        )
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise BoxPageFormatError(f"Embedded Box JSON failed to parse: {exc}") from exc
    payload = data.get(SHARED_FOLDER_KEY)
    if payload is None or "items" not in payload:
        raise BoxPageFormatError(
            f"Box page JSON is missing the {SHARED_FOLDER_KEY!r} listing."
        )
    return payload


def _item_from_raw(raw: dict) -> BoxItem:
    updated = None
    epoch = raw.get("contentUpdated") or raw.get("date")
    if epoch:
        updated = datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat()
    return BoxItem(
        type=raw["type"],
        id=str(raw["id"]),
        name=raw["name"],
        size=raw.get("itemSize") if raw["type"] == "file" else None,
        updated=updated,
    )


def download_url(file_id: str) -> str:
    return DOWNLOAD_URL.format(file_id=file_id)


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(base) / "ez-naip"


class BoxClient:
    """Lists NAIP Box folders with a persistent on-disk cache."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        refresh: bool = False,
        ttl: int = CATALOG_TTL_SECONDS,
    ) -> None:
        self.cache_dir = cache_dir or default_cache_dir()
        self.cache_path = self.cache_dir / "catalog.json"
        self.refresh = refresh
        self.ttl = ttl
        self._http = httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=60, follow_redirects=True
        )
        self._cache: dict[str, dict] = self._load_cache()

    def _load_cache(self) -> dict[str, dict]:
        try:
            with open(self.cache_path) as f:
                return json.load(f).get("folders", {})
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_cache(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".json.tmp")
        with open(tmp, "w") as f:
            json.dump({"folders": self._cache}, f)
        tmp.replace(self.cache_path)

    def _fetch_page(self, folder_id: int | str, page: int) -> dict:
        url = FOLDER_URL.format(folder_id=folder_id, page=page)
        last_exc: Exception | None = None
        for attempt in range(_MAX_ATTEMPTS):
            if attempt:
                time.sleep(2**attempt)
            try:
                resp = self._http.get(url)
                if resp.status_code in (429, 500, 502, 503, 504):
                    last_exc = BoxError(f"HTTP {resp.status_code} from Box for {url}")
                    continue
                resp.raise_for_status()
                return parse_stream_data(resp.text)
            except (httpx.HTTPError, BoxPageFormatError) as exc:
                last_exc = exc
        raise BoxError(f"Failed to list Box folder {folder_id}: {last_exc}")

    def list_folder(self, folder_id: int | str) -> list[BoxItem]:
        """Return all items in a folder, following pagination. Cached."""
        key = str(folder_id)
        if not self.refresh:
            entry = self._cache.get(key)
            if entry and time.time() - entry["fetched_at"] < self.ttl:
                return [BoxItem(**raw) for raw in entry["items"]]

        items: list[BoxItem] = []
        page = 1
        while True:
            payload = self._fetch_page(folder_id, page)
            items.extend(_item_from_raw(raw) for raw in payload["items"])
            if page >= int(payload.get("pageCount", 1)):
                break
            page += 1
            time.sleep(_POLITENESS_DELAY)

        self._cache[key] = {
            "fetched_at": time.time(),
            "items": [vars(item) for item in items],
        }
        self._save_cache()
        return items

    def close(self) -> None:
        self._http.close()
