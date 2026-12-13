"""Diagnostics for the pvnode integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant

from .const import CONF_SITE_ID
from .coordinator import PvnodeConfigEntry
from .string_entries import (
    find_site_entry,
    is_string_entry,
    loaded_site_data,
    string_entry_series,
)

TO_REDACT = {CONF_API_KEY, "site_id", "string_id", "latitude", "longitude"}

# The forecast is hundreds of timesteps long; a diagnostics download should be readable.
_SAMPLE = 3


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PvnodeConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    if is_string_entry(entry):
        return _string_diagnostics(hass, entry)

    coordinator = entry.runtime_data
    data = coordinator.data

    diagnostics: dict[str, Any] = {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
            "variability_requested": coordinator.variability_requested,
            "irradiance_requested": coordinator.irradiance_requested,
            "known_string_indexes": sorted(coordinator.known_string_indexes),
        },
    }

    if not data:
        diagnostics["forecast"] = None
        return diagnostics

    limits = data.request_limit
    diagnostics["forecast"] = {
        "computed_at": data.computed_at.isoformat() if data.computed_at else None,
        "next_poll_at": (
            data.next_poll_at.isoformat() if data.next_poll_at else None
        ),
        "included": data.included,
        "available": data.available,
        "site_timezone": data.site_timezone,
        "string_names": data.string_names,
        "counts": {
            "values": len(data.values),
            "daily": len(data.daily),
            "strings": {index: len(rows) for index, rows in data.strings.items()},
        },
        "daily": data.daily,
        # A few rows are enough to tell which fields the plan actually delivers.
        "values_sample": [
            {"timestamp": ts.isoformat(), **row}
            for ts, row in sorted(data.values.items())[:_SAMPLE]
        ],
        "request_limit": {
            "limit": limits.limit,
            "used": limits.used,
            "remaining": limits.remaining,
            "reset": limits.reset,
        },
    }
    return diagnostics


def _string_diagnostics(
    hass: HomeAssistant, entry: PvnodeConfigEntry
) -> dict[str, Any]:
    """What a string entry depends on: its site entry and the string's curve."""
    site = find_site_entry(hass, entry.data[CONF_SITE_ID])
    series = string_entry_series(hass, entry)
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "site_entry_state": site.state.value if site else None,
        "site_has_forecast": loaded_site_data(site) is not None,
        "string_found": series is not None,
        "timesteps": len(series) if series else 0,
    }
