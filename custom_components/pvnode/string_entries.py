"""String entries: one Energy dashboard forecast per pvnode string.

Home Assistant's Energy dashboard attaches a forecast to a solar source by config entry
id, one curve per entry. A site entry delivers the whole site, so a plant whose strings
are metered separately could only attach the full site curve to one of them. A string
entry closes that gap: a second, lightweight entry that points at one string of a site
entry and exposes only that string's curve.

The user never adds one by hand. With the site option `per_string_forecast` ticked, the
site entry creates one per string (sites with a single string get none: its curve is the
site curve), adds entries for strings that appear later and removes those of strings
that are gone or when the option is unticked.

A string entry owns nothing: no coordinator, no API calls, no entities. Its curve is
read from the site entry at the moment the Energy dashboard asks, so the two entries
never have to be loaded in a particular order and a string costs no request quota.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .const import (
    CONF_ENTRY_TYPE,
    CONF_PER_STRING_FORECAST,
    CONF_SITE_ID,
    CONF_STRING_ID,
    CONF_STRING_INDEX,
    DOMAIN,
    ENTRY_TYPE_STRING,
)
from .forecast import PvnodeData


def is_string_entry(entry: ConfigEntry) -> bool:
    """True for a string entry, False for a site entry."""
    return entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_STRING


def string_unique_id(site_id: str, string_key: str) -> str:
    """Unique id of the string entry for one string of a site."""
    return f"{site_id}_{string_key}"


def find_site_entry(hass: HomeAssistant, site_id: str) -> ConfigEntry | None:
    """The site entry for `site_id`, whatever its state, or None if there is none."""
    return hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, site_id)


def site_string_entries(hass: HomeAssistant, site_id: str) -> list[ConfigEntry]:
    """All string entries that point at `site_id`."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if is_string_entry(entry) and entry.data.get(CONF_SITE_ID) == site_id
    ]


def loaded_site_data(entry: ConfigEntry | None) -> PvnodeData | None:
    """The forecast of a site entry, but only while that entry is actually loaded.

    The state is checked rather than `runtime_data` alone: a site entry that was
    unloaded or failed to reload must not keep serving a frozen curve.
    """
    if entry is None or is_string_entry(entry):
        return None
    if entry.state is not ConfigEntryState.LOADED:
        return None
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return None
    return coordinator.data or None


def string_id_of(rows: dict[datetime, dict[str, Any]]) -> str | None:
    """The pvnode string id carried by a string's forecast rows, if any."""
    for row in rows.values():
        if string_id := row.get("string_id"):
            return str(string_id)
    return None


def string_series(
    data: PvnodeData, string_id: str | None, fallback_index: int | None
) -> dict[datetime, dict[str, Any]] | None:
    """The forecast rows of one string, found by its stable id.

    The positional index is only used when the entry was created without an id. When an
    id is stored and no longer present, the string is gone: returning another string's
    curve under the old title would be worse than returning nothing.
    """
    if string_id is not None:
        for rows in data.strings.values():
            if string_id_of(rows) == string_id:
                return rows
        return None
    if fallback_index is not None:
        return data.strings.get(int(fallback_index))
    return None


def string_entry_series(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[datetime, dict[str, Any]] | None:
    """The live curve of a string entry, or None while its site has none."""
    data = loaded_site_data(find_site_entry(hass, entry.data[CONF_SITE_ID]))
    if data is None:
        return None
    return string_series(
        data, entry.data.get(CONF_STRING_ID), entry.data.get(CONF_STRING_INDEX)
    )


def string_title(
    site_title: str, placeholders: dict[str, str] | None, index: int
) -> str:
    """Entry title of a string, matching the name of its device under the site.

    The Energy dashboard lists forecast entries by title alone, so the site has to be in
    it. The title is fixed at creation; renaming it in Home Assistant is always possible.
    """
    if not placeholders:
        return f"{site_title} · String {index + 1}"
    title = (
        f"{site_title} · {placeholders['direction']} {placeholders['slope']}° · "
        f"{placeholders['power']} kWp"
    )
    if position := placeholders.get("position"):
        title += f" #{position}"
    return title


# -- automatic creation / removal ----------------------------------------------


def wanted_string_entries(
    site_entry: ConfigEntry, data: PvnodeData
) -> dict[str, dict[str, Any]]:
    """Unique id -> import data of every string entry the site should have."""
    if not site_entry.options.get(CONF_PER_STRING_FORECAST):
        return {}
    # A single string's curve is the site curve: a second entry would only add noise.
    if len(data.strings) < 2:
        return {}

    site_id = site_entry.data[CONF_SITE_ID]
    wanted: dict[str, dict[str, Any]] = {}
    for index in data.string_indexes:
        string_id = string_id_of(data.strings[index])
        unique_id = string_unique_id(site_id, string_id or f"index{index}")
        wanted[unique_id] = {
            "unique_id": unique_id,
            "title": string_title(
                site_entry.title, data.string_names.get(index), index
            ),
            "data": {
                CONF_ENTRY_TYPE: ENTRY_TYPE_STRING,
                CONF_SITE_ID: site_id,
                CONF_STRING_ID: string_id,
                CONF_STRING_INDEX: index,
            },
        }
    return wanted


@callback
def async_sync_string_entries(
    hass: HomeAssistant, site_entry: ConfigEntry, data: PvnodeData | None
) -> None:
    """Bring the site's string entries in line with its option and its strings.

    Creation goes through an import flow, which keeps unique id handling (and a flow
    already in progress for the same string) in Home Assistant's hands.
    """
    if data is None:
        return
    wanted = wanted_string_entries(site_entry, data)
    existing = {
        entry.unique_id: entry
        for entry in site_string_entries(hass, site_entry.data[CONF_SITE_ID])
    }

    for unique_id, entry in existing.items():
        if unique_id not in wanted:
            hass.async_create_task(_async_remove_entry(hass, entry.entry_id))

    for unique_id, item in wanted.items():
        if unique_id not in existing:
            hass.async_create_task(
                hass.config_entries.flow.async_init(
                    DOMAIN, context={"source": SOURCE_IMPORT}, data=item
                )
            )


async def _async_remove_entry(hass: HomeAssistant, entry_id: str) -> None:
    """Remove an entry unless it is already gone."""
    if hass.config_entries.async_get_entry(entry_id) is not None:
        await hass.config_entries.async_remove(entry_id)
