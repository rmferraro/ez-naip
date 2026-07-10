"""NAIP CCM filename parsing and downloadable record metadata."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .box_client import BoxItem, download_url
from .fips import county_geoid

# Core pattern present in every CCM zip across all years:
#   ..._s_{2-letter state}{3-digit county}_{year}_...
_LOOSE_RE = re.compile(r"_s_([a-z]{2})(\d{3})_((?:19|20)\d{2})", re.I)

# Band/product code is the letter right before "_s_", at the end of a token
# like "hn", "hm", "hc", "1n", "2m": ortho_1-1_hm_s_oh145_2023_1.zip -> "m"
_BAND_RE = re.compile(r"_[0-9a-z]*?([nmc])_s_", re.I)

# Product subfolders inside a state folder: "oh_m", "ri_n", ...
_PRODUCT_FOLDER_RE = re.compile(r"^([a-z]{2})_([nmc])$", re.I)

PRODUCT_LABELS = {"m": "4-band", "n": "natural color", "c": "color infrared"}


@dataclass(frozen=True)
class CcmRecord:
    """One compressed county mosaic zip on Box."""

    state: str  # 2-letter upper, e.g. "OH"
    year: int
    county_fips: str | None  # 5-digit GEOID, e.g. "39145"
    product: str | None  # "m" | "n" | "c" | None if undeterminable
    filename: str
    size_bytes: int | None
    updated: str | None
    box_file_id: str
    download_url: str
    # Natural color was requested but only the 4-band product exists: convert
    # using the RGB bands of this (m) file. Set by the resolver.
    rgb_from_m: bool = False

    @property
    def basename(self) -> str:
        return self.filename.removesuffix(".zip").removesuffix(".ZIP")


def parse_product_folder(name: str) -> str | None:
    """Return the product code for a '{st}_{m|n|c}' subfolder name, else None."""
    match = _PRODUCT_FOLDER_RE.match(name)
    return match.group(2).lower() if match else None


def parse_ccm_filename(
    item: BoxItem, state_hint: str, product_hint: str | None = None
) -> CcmRecord | None:
    """Parse a Box file item into a CcmRecord, or None if it isn't a CCM zip.

    ``product_hint`` (from a '{st}_m'-style parent folder) wins over the
    filename band letter, since folder organization is NRCS's own labeling.
    """
    name = item.name
    if not name.lower().endswith(".zip"):
        return None
    loose = _LOOSE_RE.search(name)
    if loose is None:
        return None
    state, county_code, year = loose.groups()

    product = product_hint
    if product is None:
        band = _BAND_RE.search(name)
        product = band.group(1).lower() if band else None

    return CcmRecord(
        state=state.upper(),
        year=int(year),
        county_fips=county_geoid(state, county_code),
        product=product,
        filename=name,
        size_bytes=item.size,
        updated=item.updated,
        box_file_id=item.id,
        download_url=download_url(item.id),
    )


def human_size(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "?"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"
