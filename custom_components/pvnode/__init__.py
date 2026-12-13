"""The pvnode integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_integration

from .const import CONF_SITE_ID, DOMAIN, PLATFORMS
from .coordinator import PvnodeConfigEntry, PvnodeDataUpdateCoordinator
from .entity import site_device_fields
from .string_entries import (
    async_sync_string_entries,
    find_site_entry,
    is_string_entry,
    site_string_entries,
    wanted_string_entries,
)


async def async_setup_entry(hass: HomeAssistant, entry: PvnodeConfigEntry) -> bool:
    """Set up pvnode from a config entry."""
    if is_string_entry(entry):
        return _async_setup_string_entry(hass, entry)

    integration = await async_get_integration(hass, DOMAIN)
    coordinator = PvnodeDataUpdateCoordinator(hass, entry, version=integration.version)

    # Only hit the API when the stored forecast is actually stale. Cached responses
    # count against the monthly quota, so restarting Home Assistant must be free.
    if not await coordinator.async_restore_from_store():
        await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(coordinator.async_start_local_refresh())

    # Register the site device before the platforms: string devices link to it by
    # device id (`via_device_id`), which must already exist when they are created.
    site_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **site_device_fields(entry)
    )
    coordinator.site_device_id = site_device.id

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # String entries that waited for this site (it was disabled) would otherwise sit in
    # "retrying setup" until their backoff runs out.
    for string_entry in site_string_entries(hass, entry.data[CONF_SITE_ID]):
        if string_entry.state is ConfigEntryState.SETUP_RETRY:
            hass.config_entries.async_schedule_reload(string_entry.entry_id)

    _async_track_string_entries(hass, entry, coordinator)
    return True


@callback
def _async_track_string_entries(
    hass: HomeAssistant,
    entry: PvnodeConfigEntry,
    coordinator: PvnodeDataUpdateCoordinator,
) -> None:
    """Create and remove string entries now and whenever the wanted set changes.

    That set follows the strings in the forecast and the site option, so the sync runs
    on coordinator updates and on entry updates (the options flow). Both also fire for
    unrelated reasons, such as every local refresh, so it only acts on a real change.
    """
    last: set[str] | None = None

    @callback
    def _sync() -> None:
        nonlocal last
        if coordinator.data is None:
            return
        wanted = set(wanted_string_entries(entry, coordinator.data))
        if wanted == last:
            return
        last = wanted
        async_sync_string_entries(hass, entry, coordinator.data)

    async def _async_entry_updated(
        _hass: HomeAssistant, _entry: PvnodeConfigEntry
    ) -> None:
        _sync()

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))


def _async_setup_string_entry(hass: HomeAssistant, entry: PvnodeConfigEntry) -> bool:
    """Set up a string entry, which only needs its site entry to exist.

    The site may still be loading (startup order is not guaranteed), which is fine: the
    curve is looked up when the Energy dashboard asks for it. A disabled (or missing)
    site shows as "retrying setup" on the string entry, which recovers once the site is
    set up again.
    """
    site = find_site_entry(hass, entry.data[CONF_SITE_ID])
    if site is None or site.disabled_by is not None:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="site_missing",
            translation_placeholders={"string": entry.title},
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PvnodeConfigEntry) -> bool:
    """Unload a pvnode config entry."""
    if is_string_entry(entry):
        return True
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: PvnodeConfigEntry) -> None:
    """Remove the string entries of a site that was just removed.

    They are managed by the site entry, so they go with it. Re-adding the site with the
    option ticked creates them again.
    """
    if is_string_entry(entry):
        return
    for string_entry in site_string_entries(hass, entry.data[CONF_SITE_ID]):
        hass.async_create_task(
            hass.config_entries.async_remove(string_entry.entry_id)
        )
