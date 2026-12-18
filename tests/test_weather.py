"""Weather entity, built from the weather fields of the forecast rows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.weather import (
    DOMAIN as WEATHER_DOMAIN,
)
from homeassistant.components.weather import (
    SERVICE_GET_FORECASTS,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.pvnode.api import ForecastResult, RequestLimit

from .conftest import load_forecast, setup_integration

# 12:07 in Berlin, sun up. Seconds and microseconds on purpose: the clock rarely sits
# on a whole minute, and the current hour must still floor to 11:00:00 exactly.
NOW = datetime(2026, 12, 10, 11, 7, 13, 456789, tzinfo=UTC)
SLOT = timedelta(minutes=15)


def _row(end: datetime, **values: Any) -> dict[str, Any]:
    row = {
        "timestamp": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pv_power": 0.0,
        "temp": 5.0,
        "weather_code": 3,
        "wind_speed": 2.0,
        "relative_humidity": 80.0,
        "precipitation_mm": 0.0,
        "snow_water_equivalent": 0.0,
    }
    row.update(values)
    return row


def _rows(
    first_end: datetime, last_end: datetime, special: dict[datetime, dict]
) -> list:
    rows, end = [], first_end
    while end <= last_end:
        rows.append(_row(end, **special.get(end, {})))
        end += SLOT
    return rows


def _day(day: str, code: int = 3, low: float = 1.0, high: float = 6.0) -> dict:
    return {
        "date": day,
        "pv_energy_kwh": 10.0,
        "temp_min": low,
        "temp_max": high,
        "weather_code": code,
    }


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# The current slot (ends 11:15Z) is partly cloudy. The 13:00Z hour mixes overcast and
# rain, with 0.25 mm in each slot and temperatures 4/5/6/7. 20:00Z is a clear night.
SPECIAL = {
    _utc("2026-12-10T11:15"): {"weather_code": 2, "temp": 6.5},
    _utc("2026-12-10T13:15"): {
        "weather_code": 3,
        "temp": 4.0,
        "precipitation_mm": 0.25,
    },
    _utc("2026-12-10T13:30"): {
        "weather_code": 61,
        "temp": 5.0,
        "precipitation_mm": 0.25,
    },
    _utc("2026-12-10T13:45"): {
        "weather_code": 3,
        "temp": 6.0,
        "precipitation_mm": 0.25,
    },
    _utc("2026-12-10T14:00"): {
        "weather_code": 3,
        "temp": 7.0,
        "precipitation_mm": 0.25,
    },
    **{_utc("2026-12-10T12:00") + SLOT * i: {"weather_code": 0} for i in range(1, 5)},
    **{_utc("2026-12-10T20:00") + SLOT * i: {"weather_code": 0} for i in range(1, 5)},
}


def _payload(**overrides: Any) -> dict[str, Any]:
    # Berlin's 10 Dec runs 09 Dec 23:00Z to 10 Dec 23:00Z. Rows cover 10 and 11 Dec in
    # full, plus one stray slot of the next hour that must not become a forecast hour.
    payload = load_forecast()
    payload.update(
        values=_rows(_utc("2026-12-09T23:15"), _utc("2026-12-11T23:15"), SPECIAL),
        strings=[],
        daily=[
            _day("2026-12-09"),
            _day("2026-12-10", 61, 3.2, 6.5),
            _day("2026-12-11", 2),
            _day("2026-12-12", 0),
        ],
        computed_at="2026-12-10T11:00:00Z",
        next_poll_at="2026-12-10T11:15:00Z",
    )
    payload.update(overrides)
    return payload


@pytest.fixture
async def berlin(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Home Assistant at the fixture site, at NOW."""
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Berlin")
    hass.config.latitude = 52.5
    hass.config.longitude = 13.4


@pytest.fixture
def weather_enabled(hass: HomeAssistant, config_entry) -> None:
    """Pre-register the disabled-by-default weather entity as enabled."""
    config_entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        WEATHER_DOMAIN,
        "pvnode",
        f"{config_entry.entry_id}_weather",
        config_entry=config_entry,
    )


def _serve(mock_api, payload: dict[str, Any]) -> None:
    mock_api.async_get_forecast = AsyncMock(
        return_value=ForecastResult(payload=payload, request_limit=RequestLimit())
    )


def _weather_id(hass: HomeAssistant, entry_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        WEATHER_DOMAIN, "pvnode", f"{entry_id}_weather"
    )
    assert entity_id
    return entity_id


async def _forecast(hass: HomeAssistant, entity_id: str, kind: str) -> list[dict]:
    response = await hass.services.async_call(
        WEATHER_DOMAIN,
        SERVICE_GET_FORECASTS,
        {"entity_id": entity_id, "type": kind},
        blocking=True,
        return_response=True,
    )
    return response[entity_id]["forecast"]


async def test_current_weather_is_the_current_slot(
    hass: HomeAssistant, berlin, weather_enabled, mock_api, config_entry
) -> None:
    """State and attributes describe the slot covering now."""
    _serve(mock_api, _payload())
    await setup_integration(hass, config_entry)

    state = hass.states.get(_weather_id(hass, config_entry.entry_id))
    assert state.state == "partlycloudy"
    assert state.attributes["temperature"] == 6.5
    assert state.attributes["humidity"] == 80
    assert state.attributes["wind_speed_unit"] == "km/h"  # HA's metric default
    assert state.attributes["wind_speed"] == pytest.approx(7.2)
    assert state.attributes["attribution"] == "Data provided by pvnode"


async def test_hourly_forecast(
    hass: HomeAssistant, berlin, weather_enabled, mock_api, config_entry
) -> None:
    """Hours start at the current one, sum precipitation and take the worst code."""
    _serve(mock_api, _payload())
    await setup_integration(hass, config_entry)

    hours = await _forecast(hass, _weather_id(hass, config_entry.entry_id), "hourly")
    by_time = {datetime.fromisoformat(h["datetime"]): h for h in hours}

    assert min(by_time) == _utc("2026-12-10T11:00")  # no past hours
    rainy = by_time[_utc("2026-12-10T13:00")]
    assert rainy["condition"] == "rainy"
    assert rainy["precipitation"] == 1.0
    assert rainy["temperature"] == 5.5
    assert by_time[_utc("2026-12-10T12:00")]["condition"] == "sunny"
    assert by_time[_utc("2026-12-10T20:00")]["condition"] == "clear-night"
    # The trailing hour has one slot of four: incomplete, so left out.
    assert max(by_time) == _utc("2026-12-11T22:00")


async def test_daily_forecast(
    hass: HomeAssistant, berlin, weather_enabled, mock_api, config_entry
) -> None:
    """Days start at local midnight; precipitation only for fully covered days."""
    _serve(mock_api, _payload())
    await setup_integration(hass, config_entry)

    days = await _forecast(hass, _weather_id(hass, config_entry.entry_id), "daily")

    assert [d["datetime"] for d in days] == [
        "2026-12-10T00:00:00+01:00",
        "2026-12-11T00:00:00+01:00",
        "2026-12-12T00:00:00+01:00",
    ]
    today, tomorrow, after = days
    assert today["condition"] == "rainy"
    assert (today["templow"], today["temperature"]) == (3.2, 6.5)
    assert today["precipitation"] == 1.0
    assert tomorrow["condition"] == "partlycloudy"
    assert tomorrow["precipitation"] == 0.0
    assert after["condition"] == "sunny"  # a daytime code, never clear-night
    assert "precipitation" not in after


async def test_daily_precipitation_on_a_23_hour_day(
    hass: HomeAssistant,
    berlin,
    weather_enabled,
    freezer: FrozenDateTimeFactory,
    mock_api,
    config_entry,
) -> None:
    """The day the clocks go forward has 92 slots and still counts as covered."""
    freezer.move_to(datetime(2027, 3, 28, 9, 0, tzinfo=UTC))
    # Berlin's 28 Mar 2027 runs 27 Mar 23:00Z to 28 Mar 22:00Z.
    values = _rows(
        _utc("2027-03-27T23:15"),
        _utc("2027-03-28T22:00"),
        {_utc("2027-03-28T12:00"): {"precipitation_mm": 0.5}},
    )
    _serve(
        mock_api,
        _payload(
            values=values,
            daily=[_day("2027-03-28")],
            computed_at="2027-03-28T09:00:00Z",
            next_poll_at="2027-03-28T09:15:00Z",
        ),
    )
    await setup_integration(hass, config_entry)

    (day,) = await _forecast(hass, _weather_id(hass, config_entry.entry_id), "daily")
    assert len(values) == 92
    assert day["datetime"] == "2027-03-28T00:00:00+01:00"
    assert day["precipitation"] == 0.5


async def test_unavailable_without_weather_in_the_plan(
    hass: HomeAssistant, berlin, weather_enabled, mock_api, config_entry
) -> None:
    """A plan without the weather group yields no made-up weather."""
    payload = _payload()
    payload["available"] = [g for g in payload["available"] if g != "weather"]
    _serve(mock_api, payload)
    await setup_integration(hass, config_entry)

    entity_id = _weather_id(hass, config_entry.entry_id)
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE


async def test_subscribers_get_the_new_forecast(
    hass: HomeAssistant, berlin, weather_enabled, hass_ws_client, mock_api, config_entry
) -> None:
    """A coordinator update pushes the rebuilt forecast to subscribed clients."""
    _serve(mock_api, _payload())
    await setup_integration(hass, config_entry)
    entity_id = _weather_id(hass, config_entry.entry_id)

    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "weather/subscribe_forecast",
            "forecast_type": "daily",
            "entity_id": entity_id,
        }
    )
    assert (await client.receive_json())["success"]
    first = await client.receive_json()
    assert first["event"]["forecast"][0]["temperature"] == 6.5

    _serve(mock_api, _payload(daily=[_day("2026-12-10", 61, 3.2, 9.0)]))
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    second = await client.receive_json()
    assert second["event"]["forecast"][0]["temperature"] == 9.0


async def test_clear_sky_now_after_sunset_is_a_clear_night(
    hass: HomeAssistant,
    berlin,
    weather_enabled,
    freezer: FrozenDateTimeFactory,
    mock_api,
    config_entry,
) -> None:
    """The current condition gets the night mapping too."""
    freezer.move_to(_utc("2026-12-10T20:07"))
    _serve(mock_api, _payload(next_poll_at="2026-12-10T20:15:00Z"))
    await setup_integration(hass, config_entry)

    assert (
        hass.states.get(_weather_id(hass, config_entry.entry_id)).state == "clear-night"
    )


async def test_incomplete_current_hour_has_no_precipitation(
    hass: HomeAssistant,
    berlin,
    weather_enabled,
    freezer: FrozenDateTimeFactory,
    mock_api,
    config_entry,
) -> None:
    """A partial sum would understate the hour, so it is left out."""
    freezer.move_to(_utc("2026-12-10T11:40"))
    rows = _rows(
        _utc("2026-12-10T11:45"),
        _utc("2026-12-10T13:00"),
        {ts: {"precipitation_mm": 0.5} for ts in [_utc("2026-12-10T11:45")]},
    )
    _serve(mock_api, _payload(values=rows, next_poll_at="2026-12-10T11:45:00Z"))
    await setup_integration(hass, config_entry)

    hours = await _forecast(hass, _weather_id(hass, config_entry.entry_id), "hourly")
    assert hours[0]["datetime"] == "2026-12-10T11:00:00+00:00"
    assert "precipitation" not in hours[0]
    assert hours[1]["precipitation"] == 0.0


async def test_the_day_the_clocks_go_back(
    hass: HomeAssistant,
    berlin,
    weather_enabled,
    freezer: FrozenDateTimeFactory,
    mock_api,
    config_entry,
) -> None:
    """Both hours that read 02:00 locally stay apart; the 25-hour day is covered."""
    freezer.move_to(_utc("2027-10-30T22:05"))
    # Berlin's 31 Oct 2027 runs 30 Oct 22:00Z to 31 Oct 23:00Z: 100 slots.
    values = _rows(
        _utc("2027-10-30T22:15"),
        _utc("2027-10-31T23:00"),
        {_utc("2027-10-31T01:15"): {"precipitation_mm": 0.75}},
    )
    _serve(
        mock_api,
        _payload(
            values=values,
            daily=[_day("2027-10-31")],
            computed_at="2027-10-30T22:00:00Z",
            next_poll_at="2027-10-30T22:15:00Z",
        ),
    )
    await setup_integration(hass, config_entry)
    entity_id = _weather_id(hass, config_entry.entry_id)

    hours = await _forecast(hass, entity_id, "hourly")
    starts = [h["datetime"] for h in hours]
    assert len(values) == 100
    assert len(hours) == 25
    assert "2027-10-31T00:00:00+00:00" in starts
    assert "2027-10-31T01:00:00+00:00" in starts

    (day,) = await _forecast(hass, entity_id, "daily")
    assert day["datetime"] == "2027-10-31T00:00:00+02:00"
    assert day["precipitation"] == 0.75


async def test_a_missing_precipitation_value_means_no_sum(
    hass: HomeAssistant, berlin, weather_enabled, mock_api, config_entry
) -> None:
    """Four rows with one value missing are not a complete hour of precipitation."""
    special = {**SPECIAL, _utc("2026-12-10T13:30"): {"precipitation_mm": None}}
    values = _rows(_utc("2026-12-09T23:15"), _utc("2026-12-11T23:15"), special)
    _serve(mock_api, _payload(values=values))
    await setup_integration(hass, config_entry)
    entity_id = _weather_id(hass, config_entry.entry_id)

    hours = await _forecast(hass, entity_id, "hourly")
    rainy = next(h for h in hours if h["datetime"] == "2026-12-10T13:00:00+00:00")
    assert "precipitation" not in rainy
    today = (await _forecast(hass, entity_id, "daily"))[0]
    assert "precipitation" not in today


async def test_disabled_by_default(
    hass: HomeAssistant, berlin, mock_api, config_entry
) -> None:
    """The weather entity is opt-in, like the other weather details."""
    _serve(mock_api, _payload())
    await setup_integration(hass, config_entry)

    entity_id = _weather_id(hass, config_entry.entry_id)
    entry = er.async_get(hass).async_get(entity_id)
    assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(entity_id) is None
