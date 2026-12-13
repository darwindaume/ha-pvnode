"""Energy platform for the pvnode integration.

Implements Home Assistant's solar forecast contract so a pvnode config entry can be
picked as "Forecast production" for a solar panel on the Energy dashboard.

A site entry returns the whole site. A string entry returns one string of a site, so
that separately metered strings can each get their own forecast.

Note that the dashboard attaches this to an *existing* production meter; a forecast
is not itself a source of solar production.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .forecast import solar_forecast_wh
from .string_entries import is_string_entry, loaded_site_data, string_entry_series


async def async_get_solar_forecast(
    hass: HomeAssistant, config_entry_id: str
) -> dict[str, dict[str, float | int]] | None:
    """Return the forecast of a site or string entry as watt-hours per timestamp."""
    entry = hass.config_entries.async_get_entry(config_entry_id)
    if entry is None or entry.domain != DOMAIN:
        return None

    if is_string_entry(entry):
        series = string_entry_series(hass, entry)
    else:
        # Site level: `values[].pv_power` is already the sum across all strings.
        data = loaded_site_data(entry)
        series = data.values if data else None

    if not series:
        return None
    wh_hours = solar_forecast_wh(series)
    return {"wh_hours": wh_hours} if wh_hours else None
