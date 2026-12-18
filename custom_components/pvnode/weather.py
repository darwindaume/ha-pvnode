"""Weather entity built from the weather data pvnode ships with every forecast.

pvnode's forecast request always includes the `weather` group, so this entity costs no
extra requests. Rows describe 15-minute slots and are keyed by the slot's *end*; hours
and days are therefore built from slot starts, the same convention as the Energy
dashboard forecast in `forecast.solar_forecast_wh`.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from homeassistant.components.weather import (
    ATTR_CONDITION_CLEAR_NIGHT,
    ATTR_CONDITION_CLOUDY,
    ATTR_CONDITION_FOG,
    ATTR_CONDITION_LIGHTNING,
    ATTR_CONDITION_PARTLYCLOUDY,
    ATTR_CONDITION_POURING,
    ATTR_CONDITION_RAINY,
    ATTR_CONDITION_SNOWY,
    ATTR_CONDITION_SUNNY,
    ATTR_FORECAST_CONDITION,
    ATTR_FORECAST_HUMIDITY,
    ATTR_FORECAST_NATIVE_PRECIPITATION,
    ATTR_FORECAST_NATIVE_TEMP,
    ATTR_FORECAST_NATIVE_TEMP_LOW,
    ATTR_FORECAST_NATIVE_WIND_SPEED,
    ATTR_FORECAST_TIME,
    Forecast,
    SingleCoordinatorWeatherEntity,
    WeatherEntityFeature,
)
from homeassistant.const import (
    SUN_EVENT_SUNRISE,
    SUN_EVENT_SUNSET,
    UnitOfPrecipitationDepth,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import SLOT_MINUTES
from .coordinator import PvnodeConfigEntry, PvnodeDataUpdateCoordinator
from .entity import PvnodeSiteEntity
from .forecast import PvnodeData, number, value_now

# Entities only read already-fetched coordinator data, so updates may run unthrottled.
PARALLEL_UPDATES = 0

_SLOT = timedelta(minutes=SLOT_MINUTES)
_SLOTS_PER_HOUR = int(timedelta(hours=1) / _SLOT)

# WMO 4677 code -> Home Assistant condition, as Home Assistant's Open-Meteo integration
# maps it (copied rather than imported: another integration's constants are not API).
WMO_TO_HA_CONDITION: dict[int, str] = {
    0: ATTR_CONDITION_SUNNY,
    1: ATTR_CONDITION_SUNNY,
    2: ATTR_CONDITION_PARTLYCLOUDY,
    3: ATTR_CONDITION_CLOUDY,
    45: ATTR_CONDITION_FOG,
    48: ATTR_CONDITION_FOG,
    51: ATTR_CONDITION_RAINY,
    53: ATTR_CONDITION_RAINY,
    55: ATTR_CONDITION_RAINY,
    56: ATTR_CONDITION_RAINY,
    57: ATTR_CONDITION_RAINY,
    61: ATTR_CONDITION_RAINY,
    63: ATTR_CONDITION_RAINY,
    65: ATTR_CONDITION_POURING,
    66: ATTR_CONDITION_RAINY,
    67: ATTR_CONDITION_POURING,
    71: ATTR_CONDITION_SNOWY,
    73: ATTR_CONDITION_SNOWY,
    75: ATTR_CONDITION_SNOWY,
    77: ATTR_CONDITION_SNOWY,
    80: ATTR_CONDITION_RAINY,
    81: ATTR_CONDITION_RAINY,
    82: ATTR_CONDITION_POURING,
    85: ATTR_CONDITION_SNOWY,
    86: ATTR_CONDITION_SNOWY,
    95: ATTR_CONDITION_LIGHTNING,
    96: ATTR_CONDITION_LIGHTNING,
    99: ATTR_CONDITION_LIGHTNING,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PvnodeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the pvnode weather entity."""
    async_add_entities([PvnodeWeather(entry.runtime_data, entry)])


class _NightCheck:
    """Day or night at Home Assistant's home location, one sun lookup per date.

    pvnode does not hand back the site's coordinates with a forecast, so a site far
    from the Home Assistant home gets the home's sunrise and sunset.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Start with an empty per-date cache."""
        self._hass = hass
        self._days: dict[date, tuple[datetime | None, datetime | None]] = {}

    def __call__(self, when: datetime) -> bool:
        """True when the sun is down at `when`."""
        day = dt_util.as_local(when).date()
        if day not in self._days:
            self._days[day] = (
                get_astral_event_date(self._hass, SUN_EVENT_SUNRISE, day),
                get_astral_event_date(self._hass, SUN_EVENT_SUNSET, day),
            )
        sunrise, sunset = self._days[day]
        if sunrise is None or sunset is None:
            # Polar day or night: the day's own events don't exist; leave it as day.
            return False
        return not sunrise <= when < sunset


def _condition(code: float | None, night: bool) -> str | None:
    """Home Assistant condition for a WMO code, with clear skies at night as such."""
    if code is None:
        return None
    condition = WMO_TO_HA_CONDITION.get(int(code))
    if condition == ATTR_CONDITION_SUNNY and night:
        return ATTR_CONDITION_CLEAR_NIGHT
    return condition


def _mean(rows: list[dict[str, Any]], key: str) -> float | None:
    values = [v for row in rows if (v := number(row.get(key))) is not None]
    return round(sum(values) / len(values), 1) if values else None


def _total(rows: list[dict[str, Any]], key: str, expected: int) -> float | None:
    """Sum of `key` over the rows, or None unless all `expected` slots have a value."""
    values = [v for row in rows if (v := number(row.get(key))) is not None]
    return round(sum(values), 2) if len(values) == expected else None


def _hour_start(slot_end: datetime, tz: tzinfo) -> datetime:
    """UTC start of the site-local hour the slot ending at `slot_end` belongs to.

    Floored in UTC by the local minute offset rather than with `replace()` on a local
    time: two local hours share a wall-clock time when the clocks go back, and same-zone
    datetimes compare by wall clock, so they would fall into one bucket.
    """
    start = (slot_end - _SLOT).astimezone(UTC)
    local = start.astimezone(tz)
    return start - timedelta(
        minutes=local.minute, seconds=local.second, microseconds=local.microsecond
    )


def hourly_forecast(data: PvnodeData, night: _NightCheck) -> list[Forecast]:
    """One entry per hour from the current one on.

    Temperature, humidity and wind are the mean of the hour's slots; precipitation is
    their sum (each slot carries the amount that fell in it). The condition is the
    highest WMO code of the hour: WMO orders codes so the higher one takes precedence,
    which mostly means "the most significant weather" (the odd pair, heavy snow next to
    a light shower, reads as rain). Only the current hour may be incomplete, and then
    without precipitation, as a partial sum would understate it.
    """
    buckets: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
    for ts, row in data.values.items():
        buckets[_hour_start(ts, data.tz)].append(row)

    current = _hour_start(dt_util.utcnow() + _SLOT, data.tz)
    forecast: list[Forecast] = []
    for hour in sorted(buckets):
        if hour < current:
            continue
        rows = buckets[hour]
        complete = len(rows) == _SLOTS_PER_HOUR
        if not complete and hour != current:
            continue
        codes = [
            c for row in rows if (c := number(row.get("weather_code"))) is not None
        ]
        item: dict[str, Any] = {
            ATTR_FORECAST_TIME: hour.isoformat(),
            ATTR_FORECAST_CONDITION: _condition(
                max(codes) if codes else None, night(hour + timedelta(minutes=30))
            ),
            ATTR_FORECAST_NATIVE_TEMP: _mean(rows, "temp"),
            ATTR_FORECAST_HUMIDITY: _mean(rows, "relative_humidity"),
            ATTR_FORECAST_NATIVE_WIND_SPEED: _mean(rows, "wind_speed"),
        }
        item[ATTR_FORECAST_NATIVE_PRECIPITATION] = _total(
            rows, "precipitation_mm", _SLOTS_PER_HOUR
        )
        forecast.append(Forecast(**{k: v for k, v in item.items() if v is not None}))
    return forecast


def daily_forecast(data: PvnodeData) -> list[Forecast]:
    """One entry per site-local day from today on, from pvnode's daily summary.

    pvnode's daily code is the dominant one between 09:00 and 17:00, so it is never
    turned into a night condition. Precipitation is summed from the slots of the day
    and only given when the day is fully covered; a day has 23 or 25 hours when the
    clocks change, so the slot count is taken from the day's real length.
    """
    tz = data.tz
    today = data.local_today()
    forecast: list[Forecast] = []
    for entry in data.daily:
        try:
            day = date.fromisoformat(entry.get("date") or "")
        except ValueError:
            continue
        if day < today:
            continue
        start = datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).astimezone(
            UTC
        )
        rows = [row for ts, row in data.values.items() if start < ts <= end]
        item: dict[str, Any] = {
            ATTR_FORECAST_TIME: start.astimezone(tz).isoformat(),
            ATTR_FORECAST_CONDITION: _condition(
                number(entry.get("weather_code")), False
            ),
            ATTR_FORECAST_NATIVE_TEMP: number(entry.get("temp_max")),
            ATTR_FORECAST_NATIVE_TEMP_LOW: number(entry.get("temp_min")),
        }
        item[ATTR_FORECAST_NATIVE_PRECIPITATION] = _total(
            rows, "precipitation_mm", int((end - start) / _SLOT)
        )
        forecast.append(Forecast(**{k: v for k, v in item.items() if v is not None}))
    return forecast


class PvnodeWeather(
    PvnodeSiteEntity, SingleCoordinatorWeatherEntity[PvnodeDataUpdateCoordinator]
):
    """Current weather and hourly/daily forecast for the site."""

    _attr_name = None
    # Opt-in like the wind, humidity and precipitation sensors: it repeats the enabled
    # temperature and weather code sensors for those who want a weather card.
    _attr_entity_registry_enabled_default = False
    _attr_attribution = "Data provided by pvnode"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_native_wind_speed_unit = UnitOfSpeed.METERS_PER_SECOND
    _attr_native_precipitation_unit = UnitOfPrecipitationDepth.MILLIMETERS
    _attr_supported_features = (
        WeatherEntityFeature.FORECAST_HOURLY | WeatherEntityFeature.FORECAST_DAILY
    )

    def __init__(
        self, coordinator: PvnodeDataUpdateCoordinator, entry: PvnodeConfigEntry
    ) -> None:
        """Attach the weather entity to the site device."""
        super().__init__(coordinator, entry, "weather")

    @property
    def _data(self) -> PvnodeData | None:
        """The current refresh, when the plan includes weather."""
        data = self.coordinator.data
        return data if data is not None and data.supports_weather else None

    @property
    def available(self) -> bool:
        """Unavailable rather than made-up values when the plan lacks weather."""
        return super().available and self._data is not None

    @property
    def condition(self) -> str | None:
        """Condition in the current slot."""
        if (data := self._data) is None:
            return None
        return _condition(
            value_now(data.values, "weather_code"),
            _NightCheck(self.hass)(dt_util.utcnow()),
        )

    @property
    def native_temperature(self) -> float | None:
        """Temperature in the current slot."""
        return value_now(data.values, "temp") if (data := self._data) else None

    @property
    def humidity(self) -> float | None:
        """Relative humidity in the current slot."""
        return (
            value_now(data.values, "relative_humidity")
            if (data := self._data)
            else None
        )

    @property
    def native_wind_speed(self) -> float | None:
        """Wind speed in the current slot."""
        return value_now(data.values, "wind_speed") if (data := self._data) else None

    @callback
    def _async_forecast_hourly(self) -> list[Forecast] | None:
        """Hourly forecast, rebuilt on every coordinator update."""
        if (data := self._data) is None:
            return None
        return hourly_forecast(data, _NightCheck(self.hass))

    @callback
    def _async_forecast_daily(self) -> list[Forecast] | None:
        """Daily forecast from pvnode's daily summary."""
        if (data := self._data) is None:
            return None
        return daily_forecast(data)
