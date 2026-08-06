"""Outdoor conditions: sun, temperature, humidity, cloud.

Every value here is a pure function of virtual time and a handful of site
parameters.  Nothing is sampled, nothing is random, nothing reads the wall
clock -- run the same scenario twice and the sun is in exactly the same place.

The solar position is a real NOAA-style calculation (equation of time, solar
declination, hour angle) rather than a "sunrise is at 6am" fudge, because
Phase 3 schedules real behaviour off astronomical sunset and a fudged sunset
would make those tests agree with a lie.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from typing import Dict, Optional, Union

from sim.clock import VirtualClock

__all__ = ["Weather", "CLEAR_SKY_LUX"]

#: Illuminance of a clear sky with the sun directly overhead.
CLEAR_SKY_LUX = 100_000.0

#: Refraction-corrected solar zenith angle used for sunrise/sunset.
_SUNRISE_ZENITH_DEG = 90.833

#: Fraction of daylight a fully overcast sky removes.  Even under the heaviest
#: monsoon cloud a Kerala noon is nowhere near dark, so this is not 1.0.
_MAX_CLOUD_ATTENUATION = 0.85

DayLike = Union[date, datetime]


@dataclass
class Weather:
    """Site weather driven entirely by the virtual clock.

    Args:
        clock: the simulation clock; every reading is taken at ``clock.now``.
        lat: site latitude in degrees north (Kochi by default).
        lon: site longitude in degrees east.
        temp_min: coolest outdoor temperature of the day (deg C).
        temp_max: warmest outdoor temperature of the day (deg C).
        peak_hour: local hour at which ``temp_max`` occurs.
        humidity_min: outdoor RH at the warmest moment of the day (%).
        humidity_max: outdoor RH at the coolest moment of the day (%).
        cloud_cover: 0.0 clear sky .. 1.0 fully overcast.
    """

    clock: VirtualClock
    lat: float = 9.9312
    lon: float = 76.2673
    temp_min: float = 24.0
    temp_max: float = 34.0
    peak_hour: float = 15.0
    humidity_min: float = 60.0
    humidity_max: float = 92.0
    cloud_cover: float = 0.2
    _pinned: Dict[str, float] = field(default_factory=dict, repr=False)

    # ------------------------------------------------------------- overrides

    def override(
        self,
        *,
        temperature: Optional[float] = None,
        humidity: Optional[float] = None,
        cloud_cover: Optional[float] = None,
    ) -> None:
        """Pin a reading to a fixed value until it is cleared.

        Scenarios need to say "it is 38 degrees today" without also having to
        say what time it is.  A pinned value replaces the diurnal model
        entirely; it does not offset it.
        """
        if temperature is not None:
            self._pinned["temperature"] = float(temperature)
        if humidity is not None:
            self._pinned["humidity"] = float(humidity)
        if cloud_cover is not None:
            self._pinned["cloud_cover"] = _clamp(float(cloud_cover), 0.0, 1.0)

    def clear_override(self, *names: str) -> None:
        """Release pinned values.  With no arguments, releases all of them."""
        if not names:
            self._pinned.clear()
            return
        for name in names:
            self._pinned.pop(name, None)

    def pinned(self, name: str) -> bool:
        return name in self._pinned

    # ----------------------------------------------------------- temperature

    def temperature_at(self, when: datetime) -> float:
        """Outdoor dry-bulb temperature at an arbitrary virtual instant.

        The integrators sample the midpoint of their step, which is why this
        takes a time instead of only exposing "now".
        """
        if "temperature" in self._pinned:
            return self._pinned["temperature"]
        mean = 0.5 * (self.temp_max + self.temp_min)
        amplitude = 0.5 * (self.temp_max - self.temp_min)
        return mean + amplitude * math.cos(self._diurnal_phase(when))

    @property
    def temperature(self) -> float:
        return self.temperature_at(self.clock.now)

    def humidity_at(self, when: datetime) -> float:
        """Outdoor relative humidity (%), anti-correlated with temperature."""
        if "humidity" in self._pinned:
            return self._pinned["humidity"]
        mean = 0.5 * (self.humidity_max + self.humidity_min)
        amplitude = 0.5 * (self.humidity_max - self.humidity_min)
        return _clamp(mean - amplitude * math.cos(self._diurnal_phase(when)), 0.0, 100.0)

    @property
    def humidity(self) -> float:
        return self.humidity_at(self.clock.now)

    def _diurnal_phase(self, when: datetime) -> float:
        """Radians, zero at ``peak_hour`` so ``cos`` peaks with the heat."""
        hour = when.hour + when.minute / 60.0 + when.second / 3600.0
        return 2.0 * math.pi * (hour - self.peak_hour) / 24.0

    @property
    def cloud(self) -> float:
        return self._pinned.get("cloud_cover", _clamp(self.cloud_cover, 0.0, 1.0))

    # ------------------------------------------------------------------- sun

    def sun_elevation_deg_at(self, when: datetime) -> float:
        """Solar elevation above the horizon, degrees (negative at night)."""
        gamma = self._fractional_year(when)
        decl = self._declination(gamma)
        eqtime = self._equation_of_time(gamma)
        tz_hours = _tz_hours(when)
        offset_min = eqtime + 4.0 * self.lon - 60.0 * tz_hours
        true_solar_min = (
            when.hour * 60.0 + when.minute + when.second / 60.0 + offset_min
        )
        hour_angle = math.radians(true_solar_min / 4.0 - 180.0)
        lat = math.radians(self.lat)
        cos_zenith = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(
            decl
        ) * math.cos(hour_angle)
        return 90.0 - math.degrees(math.acos(_clamp(cos_zenith, -1.0, 1.0)))

    @property
    def sun_elevation_deg(self) -> float:
        return self.sun_elevation_deg_at(self.clock.now)

    @property
    def is_daylight(self) -> bool:
        return self.sun_elevation_deg > 0.0

    def outdoor_lux_at(self, when: datetime) -> float:
        """Horizontal illuminance outdoors, 0 at night."""
        elevation = self.sun_elevation_deg_at(when)
        if elevation <= 0.0:
            return 0.0
        clear = CLEAR_SKY_LUX * math.sin(math.radians(elevation))
        return clear * (1.0 - _MAX_CLOUD_ATTENUATION * self.cloud)

    @property
    def outdoor_lux(self) -> float:
        return self.outdoor_lux_at(self.clock.now)

    def sunrise(self, day: Optional[DayLike] = None) -> datetime:
        """Astronomical sunrise, local time, for ``day`` (default today)."""
        return self._sun_event(day, rising=True)

    def sunset(self, day: Optional[DayLike] = None) -> datetime:
        """Astronomical sunset, local time, for ``day`` (default today)."""
        return self._sun_event(day, rising=False)

    def _sun_event(self, day: Optional[DayLike], *, rising: bool) -> datetime:
        tz = self.clock.now.tzinfo
        if day is None:
            target = self.clock.now.date()
        elif isinstance(day, datetime):
            target = day.date()
        else:
            target = day
        local_noon = datetime.combine(target, dtime(12, 0), tzinfo=tz)
        gamma = self._fractional_year(local_noon)
        decl = self._declination(gamma)
        eqtime = self._equation_of_time(gamma)
        lat = math.radians(self.lat)
        denominator = math.cos(lat) * math.cos(decl)
        if abs(denominator) < 1e-12:  # pragma: no cover - polar degeneracy
            cos_ha = 0.0
        else:
            cos_ha = (
                math.cos(math.radians(_SUNRISE_ZENITH_DEG)) / denominator
                - math.tan(lat) * math.tan(decl)
            )
        # Outside +/-1 the sun never crosses the horizon that day; clamping
        # collapses the event onto solar noon or midnight, which is the least
        # surprising thing to hand back for a site that has no sunrise.
        hour_angle_deg = math.degrees(math.acos(_clamp(cos_ha, -1.0, 1.0)))
        if not rising:
            hour_angle_deg = -hour_angle_deg
        minutes_utc = 720.0 - 4.0 * (self.lon + hour_angle_deg) - eqtime
        minutes_local = minutes_utc + 60.0 * _tz_hours(local_noon)
        midnight = datetime.combine(target, dtime(0, 0), tzinfo=tz)
        return midnight + timedelta(minutes=minutes_local)

    @staticmethod
    def _fractional_year(when: datetime) -> float:
        day_of_year = when.timetuple().tm_yday
        hour = when.hour + when.minute / 60.0 + when.second / 3600.0
        return (2.0 * math.pi / 365.0) * (day_of_year - 1 + (hour - 12.0) / 24.0)

    @staticmethod
    def _declination(gamma: float) -> float:
        """Solar declination in radians (NOAA truncated Fourier series)."""
        return (
            0.006918
            - 0.399912 * math.cos(gamma)
            + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma)
            + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma)
            + 0.00148 * math.sin(3 * gamma)
        )

    @staticmethod
    def _equation_of_time(gamma: float) -> float:
        """Minutes by which true solar time leads mean solar time."""
        return 229.18 * (
            0.000075
            + 0.001868 * math.cos(gamma)
            - 0.032077 * math.sin(gamma)
            - 0.014615 * math.cos(2 * gamma)
            - 0.040849 * math.sin(2 * gamma)
        )

    def snapshot(self) -> Dict[str, float]:
        """Everything a scenario report wants to print in one dict."""
        return {
            "temperature": self.temperature,
            "humidity": self.humidity,
            "cloud_cover": self.cloud,
            "sun_elevation_deg": self.sun_elevation_deg,
            "outdoor_lux": self.outdoor_lux,
        }


def _tz_hours(when: datetime) -> float:
    offset = when.utcoffset()
    return 0.0 if offset is None else offset.total_seconds() / 3600.0


def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value
