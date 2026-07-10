"""Resolve one state's year/product filters into downloadable Box records."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Callable

from .box_client import ROOT_FOLDER_ID, BoxClient, BoxItem
from .catalog import CcmRecord, parse_ccm_filename, parse_product_folder

_YEAR_NAME_RE = re.compile(r"^(19|20)\d{2}$")
ProgressFn = Callable[[str], None]


def _noop(_message: str) -> None:
    pass


def resolve(
    client: BoxClient,
    state: str,
    years: list[int] | None = None,
    product: str | None = None,
    progress: ProgressFn = _noop,
) -> list[CcmRecord]:
    """Crawl only the requested state/year folders and select one product."""
    wanted_years = set(years) if years else None
    state = state.upper()

    progress("Listing years...")
    year_folders = [
        (int(item.name), item)
        for item in client.list_folder(ROOT_FOLDER_ID)
        if item.is_folder and _YEAR_NAME_RE.match(item.name)
    ]
    if wanted_years is not None:
        available = {year for year, _item in year_folders}
        for year in sorted(wanted_years - available):
            progress(f"[yellow]Year {year} not found on Box, skipping[/yellow]")
        year_folders = [
            (year, item) for year, item in year_folders if year in wanted_years
        ]

    records: list[CcmRecord] = []
    for year, year_folder in sorted(year_folders):
        progress(f"Listing {year}/{state}...")
        state_folder = next(
            (
                item
                for item in client.list_folder(year_folder.id)
                if item.is_folder and item.name.upper() == state
            ),
            None,
        )
        if state_folder is not None:
            records.extend(_state_records(client, state_folder, product))

    records.sort(
        key=lambda record: (record.year, record.county_fips or "", record.filename)
    )
    return records


def _state_records(
    client: BoxClient, state_folder: BoxItem, product: str | None
) -> list[CcmRecord]:
    """Read direct archives and the relevant product subfolders."""
    state = state_folder.name.upper()
    items = client.list_folder(state_folder.id)
    product_folders = {
        code: item
        for item in items
        if item.is_folder and (code := parse_product_folder(item.name)) is not None
    }

    records = [
        record
        for item in items
        if not item.is_folder
        and (record := parse_ccm_filename(item, state_hint=state)) is not None
    ]

    if product is None:
        selected_folders = next(
            ([code] for code in ("m", "n", "c") if code in product_folders), []
        )
    elif product == "n":
        # Crawl m as well so counties without an n archive can use RGB bands.
        selected_folders = [code for code in ("n", "m") if code in product_folders]
    else:
        selected_folders = [product] if product in product_folders else []

    for code in selected_folders:
        records.extend(
            record
            for item in client.list_folder(product_folders[code].id)
            if not item.is_folder
            and (
                record := parse_ccm_filename(item, state_hint=state, product_hint=code)
            )
            is not None
        )
    return _select_product(records, product)


def _select_product(records: list[CcmRecord], product: str | None) -> list[CcmRecord]:
    if product is None:
        for preferred in ("m", "n", "c"):
            selected = [record for record in records if record.product == preferred]
            if selected:
                return selected
        return records

    selected = [record for record in records if record.product == product]
    if product != "n":
        return selected

    have_n = {(record.year, record.state, record.county_fips) for record in selected}
    selected.extend(
        replace(record, rgb_from_m=True)
        for record in records
        if record.product == "m"
        and (record.year, record.state, record.county_fips) not in have_n
    )
    return selected
