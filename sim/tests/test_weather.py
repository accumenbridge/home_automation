"""Weather and solar-position tests.

The sun matters more than it looks: Phase 3 schedules real behaviour off
astronomical sunset, so a sunset that is merely "about right" would let a
scheduling bug agree with a modelling bug and both pass.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from sim.clock import IST, VirtualClock
from sim.world import Weather

KOCHI_LAT = 9.9312
KOCHI_LON = 76.2673


def make_weather(**kwargs) -> Weather:
    clock = VirtualClock(datetime(2025, 6, 1, 0, 0, tzinfo=IST))
    return Weather(clock=clock, lat=KOCHI_LAT, lon=KOCHI_LON, **kwargs)


# --------------------------------------------------------------- temperature


def test_temperature_peaks_at_peak_hour() -> None:
    weather = make_weather(temp_min=24.0, temp_max=34.0, peak_hour=15.0)
    day = weather.clock.now

    assert weather.temperature_at(day.replace(hour=15)) == pytest.approx(34.0)
    assert weather.temperature_at(day.replace(hour=3)) == pytest.approx(24.0)
    assert weather.temperature_at(day.replace(hour=9)) == pytest.approx(29.0, abs=1e-9)


def test_temperature_daily_mean_is_the_midpoint() -> None:
    weather = make_weather(temp_min=24.0, temp_max=34.0)
    start = weather.clock.now
    samples = [
        weather.temperature_at(start + timedelta(minutes=m)) for m in range(0, 1440)
    ]
    assert sum(samples) / len(samples) == pytest.approx(29.0, abs=0.01)
    assert min(samples) == pytest.approx(24.0, abs=0.01)
    assert max(samples) == pytest.approx(34.0, abs=0.01)


def test_humidity_is_anti_correlated_with_temperature() -> None:
    weather = make_weather(
        temp_min=24.0, temp_max=34.0, humidity_min=60.0, humidity_max=92.0
    )
    start = weather.clock.now
    hottest = start.replace(hour=15)
    coolest = start.replace(hour=3)

    assert weather.humidity_at(hottest) == pytest.approx(60.0)
    assert weather.humidity_at(coolest) == pytest.approx(92.0)

    temps = [weather.temperature_at(start + timedelta(hours=h)) for h in range(24)]
    rhs = [weather.humidity_at(start + timedelta(hours=h)) for h in range(24)]
    # Every hour that is hotter than the previous one must be drier than it.
    for i in range(1, 24):
        if temps[i] > temps[i - 1]:
            assert rhs[i] < rhs[i - 1]


def test_readings_follow_the_clock() -> None:
    weather = make_weather()
    midnight = weather.temperature
    weather.clock.advance(15 * 3600)
    assert weather.temperature > midnight
    assert weather.temperature == pytest.approx(weather.temp_max, abs=1e-9)


# ------------------------------------------------------------------ overrides


def test_override_pins_until_cleared() -> None:
    weather = make_weather()
    weather.override(temperature=38.0, humidity=45.0, cloud_cover=1.0)

    weather.clock.advance(6 * 3600)
    assert weather.temperature == 38.0
    assert weather.humidity == 45.0
    assert weather.cloud == 1.0
    assert weather.pinned("temperature")

    weather.clear_override("temperature")
    assert not weather.pinned("temperature")
    assert weather.temperature != 38.0
    assert weather.humidity == 45.0

    weather.clear_override()
    assert not weather.pinned("humidity")


def test_cloud_cover_scales_lux_without_extinguishing_it() -> None:
    clear = make_weather(cloud_cover=0.0)
    clear.clock.advance(12 * 3600)
    overcast = make_weather(cloud_cover=1.0)
    overcast.clock.advance(12 * 3600)

    assert clear.outdoor_lux > overcast.outdoor_lux
    # Monsoon noon is dim, not dark.
    assert overcast.outdoor_lux > 5_000.0


# ------------------------------------------------------------------ solar


def test_sun_elevation_at_kochi_in_june() -> None:
    weather = make_weather()
    noon = weather.clock.now.replace(hour=12, minute=30)
    elevation = weather.sun_elevation_deg_at(noon)
    # Kochi is 9.9 N, declination is about +22 on 1 June: the sun passes
    # roughly 12 degrees north of the zenith.
    assert 74.0 < elevation < 90.0

    midnight = weather.clock.now
    assert weather.sun_elevation_deg_at(midnight) < -50.0


def test_sunrise_and_sunset_are_plausible_for_kochi() -> None:
    weather = make_weather()
    sunrise = weather.sunrise()
    sunset = weather.sunset()

    assert sunrise.tzinfo is not None
    assert sunrise < sunset
    assert 5.5 < sunrise.hour + sunrise.minute / 60 < 6.5
    assert 18.0 < sunset.hour + sunset.minute / 60 < 19.0
    # Kerala day length barely moves across the year; June is the long end.
    day_length_h = (sunset - sunrise).total_seconds() / 3600.0
    assert 12.0 < day_length_h < 13.0


def test_sunrise_moves_with_the_season() -> None:
    weather = make_weather()
    june = weather.sunset(datetime(2025, 6, 21, tzinfo=IST))
    december = weather.sunset(datetime(2025, 12, 21, tzinfo=IST))
    assert june > december.replace(month=6, day=21)


def test_daylight_flag_agrees_with_elevation_and_lux() -> None:
    weather = make_weather()
    weather.clock.advance_to("02:00")
    assert not weather.is_daylight
    assert weather.outdoor_lux == 0.0

    weather.clock.advance_to("12:00")
    assert weather.is_daylight
    assert weather.sun_elevation_deg > 0.0
    assert weather.outdoor_lux > 40_000.0


def test_lux_is_zero_before_sunrise_and_positive_after() -> None:
    weather = make_weather(cloud_cover=0.0)
    sunrise = weather.sunrise()
    assert weather.outdoor_lux_at(sunrise - timedelta(minutes=20)) == 0.0
    assert weather.outdoor_lux_at(sunrise + timedelta(minutes=20)) > 0.0


def test_lux_tracks_the_sine_of_elevation() -> None:
    weather = make_weather(cloud_cover=0.0)
    when = weather.clock.now.replace(hour=9)
    elevation = weather.sun_elevation_deg_at(when)
    expected = 100_000.0 * math.sin(math.radians(elevation))
    assert weather.outdoor_lux_at(when) == pytest.approx(expected)


def test_weather_is_reproducible() -> None:
    first = make_weather()
    second = make_weather()
    for hours in range(0, 48, 3):
        when = first.clock.now + timedelta(hours=hours)
        assert first.temperature_at(when) == second.temperature_at(when)
        assert first.humidity_at(when) == second.humidity_at(when)
        assert first.outdoor_lux_at(when) == second.outdoor_lux_at(when)


def test_snapshot_reports_every_headline_value() -> None:
    weather = make_weather()
    weather.clock.advance(12 * 3600)
    snapshot = weather.snapshot()
    assert set(snapshot) == {
        "temperature",
        "humidity",
        "cloud_cover",
        "sun_elevation_deg",
        "outdoor_lux",
    }
    assert snapshot["outdoor_lux"] > 0.0
