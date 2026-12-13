"""String entries: one Energy dashboard forecast per pvnode string."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pvnode.api import ForecastResult
from custom_components.pvnode.const import (
    CONF_ENTRY_TYPE,
    CONF_PER_STRING_FORECAST,
    CONF_SITE_ID,
    CONF_STRING_ID,
    CONF_STRING_INDEX,
    DOMAIN,
    ENTRY_TYPE_STRING,
    SLOT_HOURS,
    SLOT_MINUTES,
)
from custom_components.pvnode.diagnostics import async_get_config_entry_diagnostics
from custom_components.pvnode.energy import async_get_solar_forecast
from custom_components.pvnode.forecast import parse_forecast
from custom_components.pvnode.string_entries import is_string_entry

from .conftest import SITE_ID, load_forecast, setup_integration

FIRST_STRING = "str_92509496"
SECOND_STRING = "str_ea194230"


def _string_entry(string_id: str | None, index: int) -> MockConfigEntry:
    """A hand-made string entry for one string of the fixture site."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"Testanlage · string {index}",
        unique_id=f"{SITE_ID}_{string_id or f'index{index}'}",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_STRING,
            CONF_SITE_ID: SITE_ID,
            CONF_STRING_ID: string_id,
            CONF_STRING_INDEX: index,
        },
    )


def _with_option(entry: MockConfigEntry, enabled: bool = True) -> MockConfigEntry:
    """A copy of the site entry fixture with the per-string option set."""
    return MockConfigEntry(
        domain=entry.domain,
        title=entry.title,
        unique_id=entry.unique_id,
        data=dict(entry.data),
        options={CONF_PER_STRING_FORECAST: enabled},
    )


def _string_entries(hass: HomeAssistant) -> dict[str, Any]:
    """Unique id -> entry of every string entry."""
    return {
        entry.unique_id: entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if is_string_entry(entry)
    }


def _serve(mock_api, payload: dict[str, Any]) -> None:
    """Make the next forecast fetch return `payload`."""
    current = mock_api.async_get_forecast.return_value
    mock_api.async_get_forecast.return_value = ForecastResult(
        payload=payload, request_limit=current.request_limit
    )


def _single_string_payload() -> dict[str, Any]:
    payload = load_forecast()
    payload["strings"] = [r for r in payload["strings"] if r["string_index"] == 0]
    return payload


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


# -- automatic creation / removal --------------------------------------------


async def test_option_off_creates_no_string_entries(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """The default: one entry per site, nothing else."""
    await setup_integration(hass, config_entry)

    assert _string_entries(hass) == {}


async def test_option_on_creates_one_entry_per_string(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Each string gets its entry, keyed by the stable string id, without a form."""
    await setup_integration(hass, _with_option(config_entry))

    entries = _string_entries(hass)
    assert set(entries) == {f"{SITE_ID}_{FIRST_STRING}", f"{SITE_ID}_{SECOND_STRING}"}
    second = entries[f"{SITE_ID}_{SECOND_STRING}"]
    assert second.data == {
        CONF_ENTRY_TYPE: ENTRY_TYPE_STRING,
        CONF_SITE_ID: SITE_ID,
        CONF_STRING_ID: SECOND_STRING,
        CONF_STRING_INDEX: 1,
    }
    assert second.title.startswith("Testanlage · ")
    assert second.state is ConfigEntryState.LOADED


async def test_a_single_string_site_gets_no_string_entry(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """One string's curve is the site curve; a second entry would only be noise."""
    _serve(mock_api, _single_string_payload())

    await setup_integration(hass, _with_option(config_entry))

    assert _string_entries(hass) == {}


async def test_strings_follow_the_forecast(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """A second string appearing creates both entries; dropping back removes them."""
    _serve(mock_api, _single_string_payload())
    site = await setup_integration(hass, _with_option(config_entry))
    assert _string_entries(hass) == {}

    _serve(mock_api, load_forecast())
    await site.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert len(_string_entries(hass)) == 2

    _serve(mock_api, _single_string_payload())
    await site.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _string_entries(hass) == {}


async def test_the_options_flow_turns_string_entries_on_and_off(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """The checkbox on the site's "Configure" dialog creates and removes them."""
    await setup_integration(hass, config_entry)

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PER_STRING_FORECAST: True}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(_string_entries(hass)) == 2

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PER_STRING_FORECAST: False}
    )
    await hass.async_block_till_done()
    assert _string_entries(hass) == {}


async def test_removing_the_site_removes_its_string_entries(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """They are managed by the site, so they go with it."""
    site = await setup_integration(hass, _with_option(config_entry))
    assert len(_string_entries(hass)) == 2

    await hass.config_entries.async_remove(site.entry_id)
    await hass.async_block_till_done()

    assert _string_entries(hass) == {}


async def test_a_string_entry_has_no_options_and_cannot_be_reconfigured(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Both are offered per entry by Home Assistant; a string follows its site."""
    await setup_integration(hass, _with_option(config_entry))
    string = _string_entries(hass)[f"{SITE_ID}_{FIRST_STRING}"]

    assert not string.supports_options
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": string.entry_id}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


# -- energy platform ---------------------------------------------------------


async def test_a_string_entry_returns_only_its_own_string(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """The point of the feature: one string's curve, not the site's."""
    site = await setup_integration(hass, _with_option(config_entry))
    string = _string_entries(hass)[f"{SITE_ID}_{SECOND_STRING}"]

    forecast = await async_get_solar_forecast(hass, string.entry_id)
    site_forecast = await async_get_solar_forecast(hass, site.entry_id)

    assert forecast == {"wh_hours": _expected_wh(SECOND_STRING)}
    assert sum(site_forecast["wh_hours"].values()) > sum(
        forecast["wh_hours"].values()
    )


async def test_a_string_entry_follows_its_string_id_when_indexes_shift(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Removing a string on the portal renumbers the rest; the id does not move."""
    await setup_integration(hass, config_entry)
    # Stored at index 0, but the forecast carries this id at index 1.
    string = await setup_integration(hass, _string_entry(SECOND_STRING, 0))

    forecast = await async_get_solar_forecast(hass, string.entry_id)

    assert forecast == {"wh_hours": _expected_wh(SECOND_STRING)}


async def test_a_vanished_string_returns_nothing(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Another string's curve under the old title would be worse than no curve."""
    await setup_integration(hass, config_entry)
    string = await setup_integration(hass, _string_entry("str_gone", 0))

    assert await async_get_solar_forecast(hass, string.entry_id) is None


async def test_an_unloaded_site_serves_no_frozen_curve(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """The site's state decides, not whatever its runtime data still holds."""
    site = await setup_integration(hass, _with_option(config_entry))
    string = _string_entries(hass)[f"{SITE_ID}_{FIRST_STRING}"]

    await hass.config_entries.async_unload(site.entry_id)
    await hass.async_block_till_done()

    assert await async_get_solar_forecast(hass, string.entry_id) is None
    assert await async_get_solar_forecast(hass, site.entry_id) is None


# -- lifecycle ---------------------------------------------------------------


async def test_a_string_entry_without_its_site_retries_setup(
    hass: HomeAssistant, mock_api
) -> None:
    """A missing site is shown on the string entry instead of an empty forecast."""
    string = await setup_integration(hass, _string_entry(FIRST_STRING, 0))

    assert string.state is ConfigEntryState.SETUP_RETRY


async def test_a_disabled_site_counts_as_missing(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """A disabled site delivers nothing, so its string must not look healthy."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_set_disabled_by(
        config_entry.entry_id, ConfigEntryDisabler.USER
    )
    string = await setup_integration(hass, _string_entry(FIRST_STRING, 0))

    assert string.state is ConfigEntryState.SETUP_RETRY


async def test_a_waiting_string_entry_recovers_with_its_site(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """A string waiting for its site loads as soon as the site is set up."""
    string = await setup_integration(hass, _string_entry(FIRST_STRING, 0))
    assert string.state is ConfigEntryState.SETUP_RETRY

    await setup_integration(hass, _with_option(config_entry))

    assert string.state is ConfigEntryState.LOADED
    assert await async_get_solar_forecast(hass, string.entry_id) is not None


async def test_string_diagnostics_redact_the_ids(
    hass: HomeAssistant, mock_api, config_entry
) -> None:
    """Diagnostics get pasted into issue trackers; ids identify the plant."""
    await setup_integration(hass, _with_option(config_entry))
    string = _string_entries(hass)[f"{SITE_ID}_{FIRST_STRING}"]

    diagnostics = await async_get_config_entry_diagnostics(hass, string)

    assert diagnostics["entry"][CONF_SITE_ID] == "**REDACTED**"
    assert diagnostics["entry"][CONF_STRING_ID] == "**REDACTED**"
    assert diagnostics["site_entry_state"] == "loaded"
    assert diagnostics["string_found"] is True
    assert diagnostics["timesteps"] > 0
