"""Roof-surface entries: one Energy dashboard forecast per pvnode string."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pvnode.const import (
    CONF_ENTRY_TYPE,
    CONF_SITE_ID,
    CONF_STRING_ID,
    CONF_STRING_INDEX,
    DOMAIN,
    ENTRY_TYPE_SURFACE,
    SLOT_HOURS,
    SLOT_MINUTES,
)
from custom_components.pvnode.diagnostics import async_get_config_entry_diagnostics
from custom_components.pvnode.energy import async_get_solar_forecast
from custom_components.pvnode.forecast import parse_forecast

from .conftest import SITE_ID, load_forecast, setup_integration

FIRST_STRING = "str_92509496"
SECOND_STRING = "str_ea194230"


def _surface_entry(string_id: str | None, index: int, **data) -> MockConfigEntry:
    """A roof-surface entry for one string of the fixture site."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"Testanlage · surface {index}",
        unique_id=f"{SITE_ID}_{string_id or f'index{index}'}",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_SURFACE,
            CONF_SITE_ID: SITE_ID,
            CONF_STRING_ID: string_id,
            CONF_STRING_INDEX: index,
            **data,
        },
    )


def _expected_wh(string_id: str) -> dict[str, float]:
    """The Energy contract dict for one string, computed straight from the fixture."""
    data = parse_forecast(load_forecast())
    rows = next(
        rows
        for rows in data.strings.values()
        if any(r.get("string_id") == string_id for r in rows.values())
    )
    slot = timedelta(minutes=SLOT_MINUTES)
    return {
        (ts - slot).isoformat(): row["pv_power"] * SLOT_HOURS
        for ts, row in rows.items()
    }


async def _open_surface_step(hass: HomeAssistant):
    """Start the user flow and choose "roof surface" in its menu."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["api_key", "surface"]
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "surface"}
    )


# -- config flow -----------------------------------------------------------


async def test_without_a_site_the_flow_starts_at_the_api_key(
    hass: HomeAssistant, mock_api
) -> None:
    """A new user has nothing to split yet, so there is no menu to wade through."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "api_key"


async def test_a_surface_entry_is_created_for_the_chosen_string(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """The entry stores the stable string id and is named like the surface's device."""
    await setup_integration(hass, config_entry)

    result = await _open_surface_step(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "surface"
    options = result["data_schema"].schema["surface"].config["options"]
    assert [o["value"] for o in options] == [
        f"{SITE_ID}|{FIRST_STRING}",
        f"{SITE_ID}|{SECOND_STRING}",
    ]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"surface": f"{SITE_ID}|{SECOND_STRING}"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == options[1]["label"]
    assert result["title"].startswith("Testanlage · ")
    assert result["data"] == {
        CONF_ENTRY_TYPE: ENTRY_TYPE_SURFACE,
        CONF_SITE_ID: SITE_ID,
        CONF_STRING_ID: SECOND_STRING,
        CONF_STRING_INDEX: 1,
    }
    entry = result["result"]
    assert entry.unique_id == f"{SITE_ID}_{SECOND_STRING}"
    assert entry.state is ConfigEntryState.LOADED


async def test_configured_surfaces_are_not_offered_again(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Each string can have one surface entry; when all have one, the step says so."""
    await setup_integration(hass, config_entry)
    await setup_integration(hass, _surface_entry(FIRST_STRING, 0))

    result = await _open_surface_step(hass)
    options = result["data_schema"].schema["surface"].config["options"]
    assert [o["value"] for o in options] == [f"{SITE_ID}|{SECOND_STRING}"]

    await setup_integration(hass, _surface_entry(SECOND_STRING, 1))
    result = await _open_surface_step(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_surfaces_available"


async def test_a_surface_cannot_be_reconfigured(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Reconfigure is offered on every entry, but a surface has no key to change."""
    await setup_integration(hass, config_entry)
    surface = await setup_integration(hass, _surface_entry(FIRST_STRING, 0))

    result = await surface.start_reconfigure_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"
    assert "api_key" not in surface.data


# -- energy platform -------------------------------------------------------


async def test_a_surface_returns_only_its_own_string(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """The point of the feature: one roof surface's curve, not the site's."""
    await setup_integration(hass, config_entry)
    surface = await setup_integration(hass, _surface_entry(SECOND_STRING, 1))

    forecast = await async_get_solar_forecast(hass, surface.entry_id)
    site = await async_get_solar_forecast(hass, config_entry.entry_id)

    assert forecast == {"wh_hours": _expected_wh(SECOND_STRING)}
    assert forecast != site
    # The site entry is unchanged by surfaces being added.
    assert sum(site["wh_hours"].values()) > sum(forecast["wh_hours"].values())


async def test_a_surface_follows_its_string_id_when_indexes_shift(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Removing a surface on the portal renumbers the rest; the id does not move."""
    await setup_integration(hass, config_entry)
    # Stored at index 0, but the forecast now carries this id at index 1.
    surface = await setup_integration(hass, _surface_entry(SECOND_STRING, 0))

    forecast = await async_get_solar_forecast(hass, surface.entry_id)

    assert forecast == {"wh_hours": _expected_wh(SECOND_STRING)}


async def test_a_vanished_string_returns_nothing(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Another surface's curve under the old title would be worse than no curve."""
    await setup_integration(hass, config_entry)
    surface = await setup_integration(hass, _surface_entry("str_gone", 0))

    assert await async_get_solar_forecast(hass, surface.entry_id) is None


async def test_an_unloaded_site_serves_no_frozen_curve(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """The site's state decides, not whatever its runtime data still holds."""
    await setup_integration(hass, config_entry)
    surface = await setup_integration(hass, _surface_entry(FIRST_STRING, 0))

    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert await async_get_solar_forecast(hass, surface.entry_id) is None
    assert await async_get_solar_forecast(hass, config_entry.entry_id) is None


# -- lifecycle -------------------------------------------------------------


async def test_a_surface_without_its_site_retries_setup(
    hass: HomeAssistant, mock_api
) -> None:
    """A missing site is shown on the surface entry instead of an empty forecast."""
    surface = await setup_integration(hass, _surface_entry(FIRST_STRING, 0))

    assert surface.state is ConfigEntryState.SETUP_RETRY


async def test_removing_the_site_flags_its_surfaces(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """The surfaces stay (they are wired into the Energy dashboard) but show the gap."""
    await setup_integration(hass, config_entry)
    surface = await setup_integration(hass, _surface_entry(FIRST_STRING, 0))
    assert surface.state is ConfigEntryState.LOADED

    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.config_entries.async_get_entry(surface.entry_id) is not None
    assert surface.state is ConfigEntryState.SETUP_RETRY


async def test_re_adding_the_site_restores_its_surfaces(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """A surface waiting for its site recovers as soon as the site is back."""
    surface = await setup_integration(hass, _surface_entry(FIRST_STRING, 0))
    assert surface.state is ConfigEntryState.SETUP_RETRY

    await setup_integration(hass, config_entry)

    assert surface.state is ConfigEntryState.LOADED
    assert await async_get_solar_forecast(hass, surface.entry_id) is not None


async def test_a_disabled_site_counts_as_missing(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """A disabled site delivers nothing, so its surface must not look healthy."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_set_disabled_by(
        config_entry.entry_id, ConfigEntryDisabler.USER
    )
    surface = await setup_integration(hass, _surface_entry(FIRST_STRING, 0))

    assert surface.state is ConfigEntryState.SETUP_RETRY


async def test_no_menu_while_the_site_is_not_loaded(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Surfaces are read from a loaded site; without one there is nothing to offer."""
    config_entry.add_to_hass(hass)  # present, but never set up

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "api_key"


async def test_surface_diagnostics_redact_the_ids(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Diagnostics get pasted into issue trackers; ids identify the plant."""
    await setup_integration(hass, config_entry)
    surface = await setup_integration(hass, _surface_entry(FIRST_STRING, 0))

    diagnostics = await async_get_config_entry_diagnostics(hass, surface)

    assert diagnostics["entry"][CONF_SITE_ID] == "**REDACTED**"
    assert diagnostics["entry"][CONF_STRING_ID] == "**REDACTED**"
    assert diagnostics["site_entry_state"] == "loaded"
    assert diagnostics["string_found"] is True
    assert diagnostics["timesteps"] > 0
