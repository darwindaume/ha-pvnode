"""Roof-surface entries: one Energy dashboard forecast per pvnode string.

Home Assistant's Energy dashboard attaches a forecast to a solar source by config entry
id, one curve per entry. A site entry delivers the whole site, so a house whose roof
surfaces are metered separately could only attach the full site curve to one of them. A
surface entry closes that gap: it is a second, lightweight entry that points at one
string of an existing site entry and exposes only that string's curve.

It owns nothing: no coordinator, no API calls, no entities. Its curve is read from the
site entry at the moment the Energy dashboard asks, so the two entries never have to be
loaded in a particular order and a surface costs no request quota.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ENTRY_TYPE,
    CONF_SITE_ID,
    CONF_STRING_ID,
    CONF_STRING_INDEX,
    DOMAIN,
    ENTRY_TYPE_SURFACE,
)
from .forecast import PvnodeData


def is_surface_entry(entry: ConfigEntry) -> bool:
    """True for a roof-surface entry, False for a site entry."""
    return entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SURFACE


def surface_unique_id(site_id: str, string_id: str) -> str:
    """Unique id of the surface entry for one string of a site."""
    return f"{site_id}_{string_id}"


def find_site_entry(hass: HomeAssistant, site_id: str) -> ConfigEntry | None:
    """The site entry for `site_id`, whatever its state, or None if there is none."""
    return hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, site_id)


def site_surface_entries(hass: HomeAssistant, site_id: str) -> list[ConfigEntry]:
    """All surface entries that point at `site_id`."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if is_surface_entry(entry) and entry.data.get(CONF_SITE_ID) == site_id
    ]


def loaded_site_data(entry: ConfigEntry | None) -> PvnodeData | None:
    """The forecast of a site entry, but only while that entry is actually loaded.

    The state is checked rather than `runtime_data` alone: a site entry that was
    unloaded or failed to reload must not keep serving a frozen curve.
    """
    if entry is None or is_surface_entry(entry):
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
    id is stored and no longer present, the surface is gone: returning another string's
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


def surface_series(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[datetime, dict[str, Any]] | None:
    """The live curve of a surface entry, or None while its site has none."""
    data = loaded_site_data(find_site_entry(hass, entry.data[CONF_SITE_ID]))
    if data is None:
        return None
    return string_series(
        data, entry.data.get(CONF_STRING_ID), entry.data.get(CONF_STRING_INDEX)
    )
