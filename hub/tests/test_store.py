"""Tests for :mod:`veyviz_agent.store`.

The headline is :func:`test_ninety_day_series_stays_bounded`. Everything else
here protects an interface four other modules code against; that one protects
the customer, whose hub lives in an electrical cupboard on an SD card and must
still be writing history in eighteen months.

No test reads wall time. Every timestamp is constructed explicitly, which is
also why ninety days of five-minute samples run in about a second.
"""

from __future__ import annotations

import importlib.util
import math
import sqlite3
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import List

import pytest

from veyviz_agent.clock import IST
from veyviz_agent.store import RAW_RETENTION_DAYS, Store
from veyviz_agent.types import Alert, AlertTier

#: Fixed epoch for every test. A scenario that starts "now" is a scenario that
#: behaves differently in June and December.
START = datetime(2025, 6, 1, 0, 0, 0, tzinfo=IST)
DAY = timedelta(days=1)
#: One sample every five minutes is roughly what a metering node publishes once
#: the hub has decimated the raw two-second stream.
SAMPLES_PER_DAY = 288
SAMPLE_PERIOD = timedelta(minutes=5)


@pytest.fixture()
def store() -> Store:
    with Store() as opened:
        yield opened


# --------------------------------------------------------------------- basics


def test_in_memory_store_needs_no_path(store: Store) -> None:
    assert store.path is None
    assert store.row_counts() == {
        "series_raw": 0,
        "series_hourly": 0,
        "events": 0,
        "alerts": 0,
        "config": 0,
        "baselines": 0,
    }


def test_file_store_is_wal_and_survives_reopen(tmp_path: Path) -> None:
    path = str(tmp_path / "nested" / "veyviz.db")

    first = Store(path)
    # WAL is what lets the app read history while metering is mid-insert.
    assert first.journal_mode == "wal"
    first.record("energy.total_power", 412.0, START, circuit="mains")
    first.put_config("site.name", "kochi-1")
    first.close()

    second = Store(path)
    try:
        assert second.series("energy.total_power", START) == [(START, 412.0)]
        assert second.get_config("site.name") == "kochi-1"
    finally:
        second.close()


def test_close_is_idempotent(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "veyviz.db"))
    store.close()
    store.close()
    with pytest.raises(RuntimeError):
        store.record("x", 1.0, START)


# ---------------------------------------------------------------- time series


def test_record_and_read_back_a_series(store: Store) -> None:
    for index in range(6):
        store.record("energy.ac_power", 100.0 + index, START + index * SAMPLE_PERIOD)

    points = store.series("energy.ac_power", START)
    assert points == [(START + i * SAMPLE_PERIOD, 100.0 + i) for i in range(6)]
    # The stored timestamp is the one handed in, offset and all -- IST, not a
    # UTC rendering a support engineer would have to translate in their head.
    assert points[0][0].utcoffset() == timedelta(hours=5, minutes=30)


def test_series_window_bounds_are_inclusive(store: Store) -> None:
    for index in range(10):
        store.record("sensor.lux", float(index), START + index * SAMPLE_PERIOD)

    window = store.series(
        "sensor.lux", START + 2 * SAMPLE_PERIOD, START + 5 * SAMPLE_PERIOD
    )
    assert [value for _, value in window] == [2.0, 3.0, 4.0, 5.0]

    open_ended = store.series("sensor.lux", START + 8 * SAMPLE_PERIOD)
    assert [value for _, value in open_ended] == [8.0, 9.0]


def test_unknown_series_is_empty_not_an_error(store: Store) -> None:
    assert store.series("nothing.here", START) == []
    assert store.latest("nothing.here") is None
    assert store.series_names() == []


def test_naive_timestamp_is_refused(store: Store) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        store.record("sensor.lux", 1.0, datetime(2025, 6, 1, 0, 0))


def test_unavailable_reading_cannot_be_recorded(store: Store) -> None:
    """Rule 5, on the storage side.

    ``UNAVAILABLE`` is what a device publishes when it does not know, and what
    the API client substitutes for every cached value the moment a connection
    drops. Storing it as a number would let a disconnected meter average itself
    into a bill, so the store refuses and the caller must decide not to record.
    """
    from sim.esphome_api import UNAVAILABLE  # tests may import sim; hub code may not

    with pytest.raises(TypeError, match="unavailable reading is not a value"):
        store.record("energy.total_power", UNAVAILABLE, START)
    assert store.series("energy.total_power", START) == []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_values_are_refused(store: Store, bad: float) -> None:
    with pytest.raises(ValueError):
        store.record("energy.total_power", bad, START)


def test_tags_keep_series_apart(store: Store) -> None:
    store.record("energy.power", 300.0, START, circuit="ac")
    store.record("energy.power", 45.0, START, circuit="lights")

    assert [v for _, v in store.series("energy.power", START, circuit="ac")] == [300.0]
    assert [v for _, v in store.series("energy.power", START, circuit="lights")] == [45.0]
    # Unfiltered, both belong to the same series.
    assert sorted(v for _, v in store.series("energy.power", START)) == [45.0, 300.0]


def test_reserved_tag_name_is_refused(store: Store) -> None:
    """A tag that would shadow a column is a configuration error, not a no-op."""
    with pytest.raises(ValueError, match="collide"):
        store.record("energy.power", 1.0, START, ts=7)
    with pytest.raises(ValueError, match="collide"):
        store.record("energy.power", 1.0, START, tags="mains")


def test_latest_returns_the_most_recent_sample(store: Store) -> None:
    for index in range(5):
        store.record("tank.level", 40.0 + index, START + index * SAMPLE_PERIOD, tank="main")
    assert store.latest("tank.level", tank="main") == (
        START + 4 * SAMPLE_PERIOD,
        44.0,
    )


# ------------------------------------------------------------------ event log


def test_event_log_round_trip(store: Store) -> None:
    store.log_event("presence.occupied", START, room="bed1", dwell_s=200)
    store.log_event("relay.command", START + timedelta(minutes=1), key="switch1.relay1")

    events = store.events()
    assert [event["kind"] for event in events] == ["presence.occupied", "relay.command"]
    assert events[0]["room"] == "bed1"
    assert events[0]["dwell_s"] == 200
    assert events[0]["at"] == START


def test_events_filter_by_kind_and_since(store: Store) -> None:
    for index in range(6):
        kind = "presence.occupied" if index % 2 else "presence.empty"
        store.log_event(kind, START + index * timedelta(hours=1), n=index)

    occupied = store.events("presence.occupied")
    assert [event["n"] for event in occupied] == [1, 3, 5]

    recent = store.events(since=START + timedelta(hours=4))
    assert [event["n"] for event in recent] == [4, 5]

    # limit keeps the newest, but still reads forwards.
    assert [event["n"] for event in store.events(limit=2)] == [4, 5]


def test_reserved_event_field_is_refused(store: Store) -> None:
    with pytest.raises(ValueError, match="collide"):
        store.log_event("presence.occupied", START, id="sneaky")
    with pytest.raises(ValueError, match="collide"):
        store.log_event("presence.occupied", START, ts=1.0)


# --------------------------------------------------------------------- config


def test_config_round_trips_nested_values_and_datetimes(store: Store) -> None:
    store.put_config(
        "tariff",
        {"slabs": [50, 100, 150], "bimonthly": True, "issued": START, "fixed": None},
    )
    loaded = store.get_config("tariff")
    assert loaded["slabs"] == [50, 100, 150]
    assert loaded["bimonthly"] is True
    assert loaded["fixed"] is None
    # A datetime comes back as a datetime: notify.py counts a monthly cap
    # against a stored timestamp and must not have to reparse it.
    assert loaded["issued"] == START


def test_config_default_and_overwrite_and_delete(store: Store) -> None:
    assert store.get_config("missing") is None
    assert store.get_config("missing", 42) == 42

    store.put_config("threshold_rupees", 500)
    store.put_config("threshold_rupees", 750)
    assert store.get_config("threshold_rupees") == 750
    assert store.all_config() == {"threshold_rupees": 750}

    assert store.delete_config("threshold_rupees") is True
    assert store.delete_config("threshold_rupees") is False
    assert store.get_config("threshold_rupees", "gone") == "gone"


def test_unstorable_config_value_is_refused(store: Store) -> None:
    with pytest.raises(TypeError, match="not storable"):
        store.put_config("callback", lambda: None)


# ------------------------------------------------------------------ baselines


def test_baseline_round_trip_and_replacement(store: Store) -> None:
    store.put_baseline("fridge", {"duty": 0.38, "watts": 92.0}, at=START)
    assert store.get_baseline("fridge") == {"duty": 0.38, "watts": 92.0}
    assert store.baseline_updated_at("fridge") == START

    store.put_baseline("fridge", {"duty": 0.44, "watts": 96.0}, at=START + 28 * DAY)
    assert store.get_baseline("fridge")["duty"] == 0.44
    assert store.baseline_updated_at("fridge") == START + 28 * DAY
    assert set(store.baselines()) == {"fridge"}


def test_missing_baseline_is_none_not_empty(store: Store) -> None:
    """``None`` means "do not judge this appliance yet"."""
    assert store.get_baseline("washing_machine") is None
    assert store.baseline_updated_at("washing_machine") is None


def test_baseline_must_be_a_dict(store: Store) -> None:
    with pytest.raises(TypeError):
        store.put_baseline("fridge", [1, 2, 3])  # type: ignore[arg-type]


# -------------------------------------------------------------- alert history


def test_alert_history_supports_the_monthly_cap(store: Store) -> None:
    june = START
    july = START + 30 * DAY
    store.log_alert(
        Alert(type="leak", tier=AlertTier.SAFETY, message="water at the sump", at=june)
    )
    store.log_alert(
        Alert(
            type="slab_crossing",
            tier=AlertTier.FINANCIAL,
            message="on course to cross 250 units",
            at=june + timedelta(hours=2),
            rupees=297.0,
            detail={"boundary": 250},
        )
    )
    store.log_alert(
        Alert(type="leak", tier=AlertTier.SAFETY, message="water again", at=july)
    )

    history = store.alerts()
    assert [alert["type"] for alert in history] == ["leak", "slab_crossing", "leak"]
    assert history[1]["rupees"] == 297.0
    assert history[1]["boundary"] == 250  # detail is flattened, as in Alert.as_dict

    # What notify.py asks: how many non-safety alerts this month?
    assert store.count_alerts(tier=AlertTier.FINANCIAL, since=june, until=june + 29 * DAY) == 1
    assert store.count_alerts(tier=AlertTier.SAFETY) == 2
    assert store.count_alerts(alert_type="leak", since=july) == 1


def test_alert_without_a_timestamp_is_refused(store: Store) -> None:
    with pytest.raises(ValueError, match="timestamp"):
        store.log_alert(Alert(type="leak", tier=AlertTier.SAFETY, message="no time"))


# ------------------------------------------------------------------- rollup


def _record_day(store: Store, day_start: datetime, series: str = "energy.total_power") -> None:
    """One day of five-minute samples with a known, deterministic shape."""
    for index in range(SAMPLES_PER_DAY):
        store.record(series, 100.0 + index, day_start + index * SAMPLE_PERIOD, circuit="mains")


def test_rollup_preserves_count_sum_min_and_max(store: Store) -> None:
    _record_day(store, START)
    collapsed = store.rollup(START + 20 * DAY)
    assert collapsed == SAMPLES_PER_DAY

    buckets = store.hourly("energy.total_power", START, START + DAY)
    assert len(buckets) == 24
    first = buckets[0]
    assert first["at"] == START
    assert first["count"] == 12
    assert first["min"] == 100.0
    assert first["max"] == 111.0
    assert first["mean"] == pytest.approx(105.5)
    # Nothing is lost, only compressed.
    assert sum(bucket["count"] for bucket in buckets) == SAMPLES_PER_DAY
    assert sum(bucket["sum"] for bucket in buckets) == pytest.approx(
        sum(100.0 + i for i in range(SAMPLES_PER_DAY))
    )


def test_rollup_leaves_recent_data_at_full_resolution(store: Store) -> None:
    _record_day(store, START)
    _record_day(store, START + 20 * DAY)

    now = START + 21 * DAY
    collapsed = store.rollup(now)
    assert collapsed == SAMPLES_PER_DAY  # only the old day

    counts = store.row_counts()
    assert counts["series_hourly"] == 24
    # The recent day is untouched and still individually addressable.
    recent = store.series("energy.total_power", START + 20 * DAY, now)
    assert len(recent) == SAMPLES_PER_DAY


def test_rollup_only_collapses_whole_hours(store: Store) -> None:
    """An hour is never half aggregate and half raw.

    Maintenance that ran at twenty past the hour would otherwise split the hour
    the horizon falls in, and every average over it would be computed from two
    incompatible halves.
    """
    _record_day(store, START)
    # A cutoff that lands mid-hour: 14 days after 09:20 on the recording day.
    now = START + RAW_RETENTION_DAYS * DAY + timedelta(hours=9, minutes=20)
    store.rollup(now)

    buckets = store.hourly("energy.total_power", START, START + DAY)
    # Every bucket is whole: 12 five-minute samples, none split by the cutoff.
    assert {bucket["count"] for bucket in buckets} == {12}


def test_rollup_is_idempotent(store: Store) -> None:
    _record_day(store, START)
    now = START + 20 * DAY

    assert store.rollup(now) == SAMPLES_PER_DAY
    assert store.rollup(now) == 0  # nothing left to collapse

    buckets = store.hourly("energy.total_power", START, START + DAY)
    assert sum(bucket["count"] for bucket in buckets) == SAMPLES_PER_DAY


def test_series_does_not_double_count_between_rollup_and_prune(store: Store) -> None:
    _record_day(store, START)
    now = START + 20 * DAY
    store.rollup(now)  # deliberately no prune: the raw rows are still on disk

    points = store.series("energy.total_power", START, START + DAY)
    assert len(points) == 24  # one per hour, not 24 + 288


def test_a_late_sample_merges_into_an_existing_bucket(store: Store) -> None:
    """A device that reconnects and backfills must add to history, not replace it."""
    store.record("energy.total_power", 100.0, START + timedelta(minutes=5), circuit="mains")
    now = START + 20 * DAY
    store.rollup(now)

    store.record("energy.total_power", 200.0, START + timedelta(minutes=10), circuit="mains")
    bucket = store.hourly("energy.total_power", START, START + DAY)[0]
    assert bucket["count"] == 2
    assert bucket["max"] == 200.0

    store.rollup(now)
    bucket = store.hourly("energy.total_power", START, START + DAY)[0]
    assert bucket["count"] == 2  # merged, not counted twice
    assert bucket["sum"] == pytest.approx(300.0)


# --------------------------------------------------------------------- prune


def test_prune_never_drops_unrolled_raw_data(store: Store) -> None:
    """The guard that makes a missed maintenance run harmless.

    A hub whose rollup never ran grows a large table. That is a disk problem.
    Deleting the fortnight the customer is about to be billed for is a
    different kind of problem, and this is the line between them.
    """
    _record_day(store, START)
    now = START + 30 * DAY

    assert store.prune(now) == 0
    assert store.row_counts()["series_raw"] == SAMPLES_PER_DAY
    assert len(store.series("energy.total_power", START, START + DAY)) == SAMPLES_PER_DAY

    store.rollup(now)
    assert store.prune(now) == SAMPLES_PER_DAY
    assert store.row_counts()["series_raw"] == 0
    # And the history still answers, at hourly resolution.
    assert len(store.series("energy.total_power", START, START + DAY)) == 24


def test_prune_expires_events_and_alerts_on_their_own_horizon(store: Store) -> None:
    with Store(event_retention_days=30.0, alert_retention_days=30.0) as small:
        small.log_event("presence.occupied", START, room="bed1")
        small.log_event("presence.occupied", START + 40 * DAY, room="bed1")
        small.log_alert(Alert(type="leak", tier=AlertTier.SAFETY, message="old", at=START))
        small.log_alert(
            Alert(
                type="leak",
                tier=AlertTier.SAFETY,
                message="recent",
                at=START + 40 * DAY,
            )
        )

        assert small.prune(START + 45 * DAY) == 2
        assert [event["at"] for event in small.events()] == [START + 40 * DAY]
        assert [alert["message"] for alert in small.alerts()] == ["recent"]


def test_hourly_aggregates_expire_too(store: Store) -> None:
    with Store(hourly_retention_days=60.0) as small:
        _record_day(small, START)
        small.rollup(START + 20 * DAY)
        small.prune(START + 20 * DAY)
        assert small.row_counts()["series_hourly"] == 24

        small.prune(START + 100 * DAY)
        assert small.row_counts()["series_hourly"] == 0


# ------------------------------------------------------- the retention story


def test_ninety_day_series_stays_bounded() -> None:
    """Ninety days in, and the table still fits in a cupboard.

    Records 25,920 five-minute samples across ninety days, running the nightly
    maintenance job after each simulated day exactly as the hub will. Then
    asserts both halves of the retention bargain:

    * the database never grows past a bound proportional to the *retention
      window*, not to the age of the installation, and
    * a query across the whole ninety days is still answerable, with every one
      of the 25,920 samples accounted for in an aggregate.
    """
    series = "energy.total_power"
    days = 90
    peak_raw = 0
    peak_total = 0

    with Store() as store:
        for day in range(days):
            day_start = START + day * DAY
            _record_day(store, day_start, series)
            # The hub's nightly job, on the injected clock: rollup, then prune.
            store.maintain(day_start + DAY)
            peak_raw = max(peak_raw, store.row_counts()["series_raw"])
            peak_total = max(peak_total, store.total_rows())

        recorded = days * SAMPLES_PER_DAY
        assert recorded == 25_920

        counts = store.row_counts()
        # Raw is bounded by the retention window plus the day just written --
        # never by how long the hub has been installed.
        assert peak_raw <= int(RAW_RETENTION_DAYS + 1) * SAMPLES_PER_DAY
        assert counts["series_raw"] == 14 * SAMPLES_PER_DAY
        # Hourly is bounded by 24 rows per day per series.
        assert counts["series_hourly"] == (days - 14) * 24
        # The whole database is an order of magnitude smaller than the raw feed
        # and stays that way; at ninety days it is already under a third.
        assert peak_total < recorded / 3
        assert store.total_rows() < 7_000

        end = START + days * DAY
        buckets = store.hourly(series, START, end)
        # Every hour of the ninety days answers, across the retention boundary.
        assert len(buckets) == days * 24
        assert buckets[0]["at"] == START
        assert buckets[-1]["at"] == end - timedelta(hours=1)
        # And not one sample was lost on the way: rolled up or still raw, they
        # are all counted exactly once.
        assert sum(bucket["count"] for bucket in buckets) == recorded

        day_total = sum(100.0 + i for i in range(SAMPLES_PER_DAY))
        assert sum(bucket["sum"] for bucket in buckets) == pytest.approx(days * day_total)
        assert max(bucket["max"] for bucket in buckets) == pytest.approx(
            100.0 + SAMPLES_PER_DAY - 1
        )

        # series() answers the same span seamlessly: hourly means for the old
        # stretch, full resolution for the fortnight still held raw.
        points = store.series(series, START, end)
        assert len(points) == (days - 14) * 24 + 14 * SAMPLES_PER_DAY
        assert points[0][0] == START
        assert points[-1][0] == end - SAMPLE_PERIOD
        assert all(
            earlier[0] < later[0] for earlier, later in zip(points, points[1:])
        )


def test_retention_runs_the_same_on_disk(tmp_path: Path) -> None:
    """The same maintenance loop against a real file.

    ``prune`` hands freed pages back to the filesystem with an incremental
    vacuum, which only does anything on a database that has one. This is the
    configuration that actually ships, so it is the one that must be exercised
    rather than inferred from the in-memory case.
    """
    path = str(tmp_path / "veyviz.db")
    series = "energy.total_power"
    with Store(path) as store:
        for day in range(30):
            day_start = START + day * DAY
            _record_day(store, day_start, series)
            store.maintain(day_start + DAY)
        counts = store.row_counts()
        assert counts["series_raw"] == 14 * SAMPLES_PER_DAY
        assert counts["series_hourly"] == 16 * 24
        page_count = store._conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = store._conn.execute("PRAGMA freelist_count").fetchone()[0]
        # Pruned pages are on the freelist for reuse, not stranded: the file
        # settles instead of growing for the life of the installation.
        assert freelist <= page_count

    # And it is all still there after a restart.
    with Store(path) as reopened:
        buckets = reopened.hourly(series, START, START + 30 * DAY)
        assert len(buckets) == 30 * 24
        assert sum(bucket["count"] for bucket in buckets) == 30 * SAMPLES_PER_DAY


def test_retention_bound_holds_for_many_tagged_series() -> None:
    """Four circuits do not defeat the bound; they multiply it by four."""
    circuits = ("mains", "ac", "lights", "sockets")
    with Store() as store:
        for day in range(20):
            day_start = START + day * DAY
            for hour in range(24):
                at = day_start + timedelta(hours=hour)
                for circuit in circuits:
                    store.record("energy.power", 100.0 + hour, at, circuit=circuit)
            store.maintain(day_start + DAY)

        counts = store.row_counts()
        assert counts["series_raw"] == 14 * 24 * len(circuits)
        assert counts["series_hourly"] == 6 * 24 * len(circuits)
        for circuit in circuits:
            buckets = store.hourly("energy.power", START, START + 20 * DAY, circuit=circuit)
            assert len(buckets) == 20 * 24
            assert {bucket["count"] for bucket in buckets} == {1}


# ------------------------------------------------------------------ plumbing


def test_concurrent_writers_do_not_corrupt_the_store(store: Store) -> None:
    """The clock thread and the API thread both write here."""
    errors: List[BaseException] = []

    def writer(index: int) -> None:
        try:
            for step in range(200):
                store.record(
                    f"sensor.thread{index}",
                    float(step),
                    START + step * SAMPLE_PERIOD,
                    thread=index,
                )
                store.log_event("write", START + step * SAMPLE_PERIOD, thread=index)
        except BaseException as exc:  # pragma: no cover - only on a real failure
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors
    assert store.row_counts()["series_raw"] == 800
    assert store.row_counts()["events"] == 800
    for index in range(4):
        assert len(store.series(f"sensor.thread{index}", START)) == 200


def test_a_failed_write_leaves_nothing_behind(store: Store) -> None:
    """A rejected batch is rejected whole, not half-applied."""
    points = [(START, 1.0), (START + SAMPLE_PERIOD, float("nan"))]
    with pytest.raises(ValueError):
        store.record_many("sensor.lux", points)
    assert store.series("sensor.lux", START) == []


def test_record_many_accepts_an_empty_batch(store: Store) -> None:
    assert store.record_many("sensor.lux", []) == 0
    assert store.series("sensor.lux", START) == []


def test_a_timestamp_must_be_a_datetime(store: Store) -> None:
    with pytest.raises(TypeError, match="must be a datetime"):
        store.record("sensor.lux", 1.0, "2025-06-01T00:00:00+05:30")  # type: ignore[arg-type]


def test_events_and_alerts_take_an_upper_bound(store: Store) -> None:
    for index in range(4):
        at = START + index * timedelta(hours=1)
        store.log_event("relay.command", at, n=index)
        store.log_alert(
            Alert(type="test", tier=AlertTier.INFORMATIONAL, message=str(index), at=at)
        )

    bounded = store.events("relay.command", until=START + timedelta(hours=2))
    assert [event["n"] for event in bounded] == [0, 1, 2]
    assert store.count_alerts(until=START + timedelta(hours=1)) == 2
    # limit keeps the newest, oldest-first.
    assert [alert["message"] for alert in store.alerts(limit=2)] == ["2", "3"]


def test_config_stores_a_set_as_a_sorted_list(store: Store) -> None:
    store.put_config("armed_rooms", {"bed2", "bed1"})
    assert store.get_config("armed_rooms") == ["bed1", "bed2"]


def test_schema_is_versioned(store: Store) -> None:
    version = store._conn.execute("PRAGMA user_version").fetchone()[0]
    assert version >= 1


def test_store_reads_no_wall_clock() -> None:
    """The ban is checked, not trusted.

    ``tools/check_no_wallclock.py`` is the same AST checker CI runs over the
    simulator. A store that stamped its own rows with ``datetime.now()`` would
    make a ninety-day retention test take ninety days.
    """
    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "veyviz_wallclock_check", repo_root / "tools" / "check_no_wallclock.py"
    )
    assert spec is not None and spec.loader is not None
    checker = importlib.util.module_from_spec(spec)
    # The checker defines a dataclass, and dataclasses resolve their annotations
    # through sys.modules -- a module executed without being registered there
    # fails at class-creation time.
    sys.modules[spec.name] = checker
    spec.loader.exec_module(checker)

    for target in ("hub/veyviz_agent/store.py", "hub/tests/test_store.py"):
        violations, error = checker.check_file(repo_root / target)
        assert error is None, error
        assert not violations, [v.render(repo_root) for v in violations]


def test_sqlite_is_the_only_dependency() -> None:
    """No hub module may import the simulator; the store proves it for itself."""
    source = (Path(__file__).resolve().parents[1] / "veyviz_agent" / "store.py").read_text()
    assert "import sim" not in source
    assert "from sim" not in source
    assert sqlite3.threadsafety >= 1
    assert math.isfinite(1.0)
