"""The pvnode integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_integration

from .const import CONF_SITE_ID, DOMAIN, PLATFORMS
from .coordinator import PvnodeConfigEntry, PvnodeDataUpdateCoordinator
from .entity import site_device_fields
from .surface import find_site_entry, is_surface_entry, site_surface_entries


async def async_setup_entry(hass: HomeAssistant, entry: PvnodeConfigEntry) -> bool:
    """Set up pvnode from a config entry."""
    if is_surface_entry(entry):
        return _async_setup_surface_entry(hass, entry)

    integration = await async_get_integration(hass, DOMAIN)
    coordinator = PvnodeDataUpdateCoordinator(hass, entry, version=integration.version)

    # Only hit the API when the stored forecast is actually stale. Cached responses
    # count against the monthly quota, so restarting Home Assistant must be free.
    if not await coordinator.async_restore_from_store():
        await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(coordinator.async_start_local_refresh())

    # Register the site device before the platforms: roof-surface devices link to it by
    # device id (`via_device_id`), which must already exist when they are created.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **site_device_fields(entry)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Roof surfaces that waited for this site (it was removed and added again, or was
    # disabled) would otherwise sit in "retrying setup" until their backoff runs out.
    for surface in site_surface_entries(hass, entry.data[CONF_SITE_ID]):
        if surface.state is ConfigEntryState.SETUP_RETRY:
            hass.config_entries.async_schedule_reload(surface.entry_id)
    return True


def _async_setup_surface_entry(hass: HomeAssistant, entry: PvnodeConfigEntry) -> bool:
    """Set up a roof-surface entry, which only needs its site entry to exist.

    The site may still be loading (startup order is not guaranteed), which is fine: the
    curve is looked up when the Energy dashboard asks for it. Only a site entry that is
    gone altogether (or disabled) is worth surfacing, as "retrying setup" on the surface
    entry, which recovers once the site is set up again.
    """
    site = find_site_entry(hass, entry.data[CONF_SITE_ID])
    if site is None or site.disabled_by is not None:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="site_missing",
            translation_placeholders={"surface": entry.title},
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PvnodeConfigEntry) -> bool:
    """Unload a pvnode config entry."""
    if is_surface_entry(entry):
        return True
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: PvnodeConfigEntry) -> None:
    """Re-check the roof-surface entries of a site that was just removed.

    They are kept rather than deleted along with it: each one is attached to a solar
    source on the Energy dashboard, and re-adding the site should bring that back
    without setting it up again. Reloading them moves them to "retrying setup", so the
    missing site shows up instead of a forecast that silently went empty.
    """
    if is_surface_entry(entry):
        return
    for surface in site_surface_entries(hass, entry.data[CONF_SITE_ID]):
        hass.config_entries.async_schedule_reload(surface.entry_id)
