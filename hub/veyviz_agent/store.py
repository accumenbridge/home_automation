"""Durable state for the hub: time series, events, config, baselines, alerts.

This is the only file on the hub that owns a disk. Everything else asks it for
history and hands it numbers.

WHY THE RETENTION POLICY IS PART OF THE SCHEMA
----------------------------------------------
A metering node publishes power every couple of seconds. A house with four
circuits, a tank and three presence nodes writes a few million rows a month, and
the hub lives in an electrical cupboard on an SD card that nobody will ever look
at until it is full. A store that grows without bound is not a performance
problem, it is a support call in eighteen months and a customer whose automation
stopped without saying why.

So retention is not an optional maintenance job bolted on later:

* raw samples are kept for :data:`RAW_RETENTION_DAYS` (14) days,
* everything older is collapsed into one row per (series, tags, clock hour) by
  :meth:`Store.rollup`, carrying count/sum/min/max so an average over ninety
  days is still exact and a peak is still a peak,
* :meth:`Store.prune` then deletes the raw rows -- **but only ones that were
  already rolled up**, so no code path can drop a sample that has not been
  accounted for somewhere,
* hourly rows, events and alert history have their own (much longer) horizons,
  because 24 rows a day per series is cheap and a year of it is still small.

``tests/test_store.py::test_ninety_day_series_stays_bounded`` records ninety
days of five-minute samples, runs the nightly maintenance after each simulated
day and asserts both halves of the bargain: the table never grows past a bound,
and a query across the whole ninety days still answers with every one of the
25,920 samples accounted for.

TIME
----
Datetimes are timezone-aware, always, and stored as ISO strings exactly as
handed in -- ``2025-06-01T00:05:00+05:30``, not an epoch integer a human cannot
read with ``sqlite3`` on a support call. Each row *also* carries the epoch as a
REAL, because ISO strings only sort correctly when every row shares one offset
and one microsecond format, and range queries must not depend on that holding.

Nothing here reads the clock. Every method that needs to know the time is given
it, which is what lets a ninety-day retention test run in under a second.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from veyviz_agent.types import Alert, AlertTier

__all__ = [
    "Store",
    "RAW_RETENTION_DAYS",
    "HOURLY_RETENTION_DAYS",
    "EVENT_RETENTION_DAYS",
    "ALERT_RETENTION_DAYS",
    "SCHEMA_VERSION",
]

#: Days of full-resolution samples kept before rollup takes over.
RAW_RETENTION_DAYS = 14.0
#: Days of hourly aggregates kept. Two years of "was last April worse than this
#: April" for the cost of 24 rows a day per series.
HOURLY_RETENTION_DAYS = 730.0
#: Days of event log kept -- long enough that a yearly comparison has something
#: to compare against.
EVENT_RETENTION_DAYS = 400.0
#: Days of alert history kept. The notification cap counts against this table,
#: so it must outlive any window the cap is measured over.
ALERT_RETENTION_DAYS = 400.0

SCHEMA_VERSION = 1

_HOUR = 3600.0

#: Column names :meth:`Store.record` owns. A tag by any of these names would be
#: silently swallowed by the row it collides with, so it is rejected instead.
#: (``series``, ``value`` and ``at`` are also the method's own parameters, so
#: Python rejects those before the check is reached -- both routes end in an
#: exception, which is the only outcome that matters.)
_RESERVED_TAGS = frozenset(
    {"series", "value", "at", "ts", "tags", "rolled", "id", "hour_ts", "hour_at"}
)
#: Same idea for :meth:`Store.log_event`: these keys are the envelope, not the
#: payload, and a field named ``kind`` would shadow the event's own kind.
_RESERVED_EVENT_FIELDS = frozenset({"kind", "at", "ts", "id", "fields"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS series_raw (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    series  TEXT NOT NULL,
    tags    TEXT NOT NULL DEFAULT '{}',
    ts      REAL NOT NULL,
    at      TEXT NOT NULL,
    value   REAL NOT NULL,
    hour_ts REAL NOT NULL,
    hour_at TEXT NOT NULL,
    rolled  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_raw_series ON series_raw(series, ts);
CREATE INDEX IF NOT EXISTS ix_raw_rolled ON series_raw(rolled, hour_ts);

CREATE TABLE IF NOT EXISTS series_hourly (
    series    TEXT NOT NULL,
    tags      TEXT NOT NULL,
    hour_ts   REAL NOT NULL,
    hour_at   TEXT NOT NULL,
    n         INTEGER NOT NULL,
    total     REAL NOT NULL,
    min_value REAL NOT NULL,
    max_value REAL NOT NULL,
    PRIMARY KEY (series, tags, hour_ts)
);
CREATE INDEX IF NOT EXISTS ix_hourly_series ON series_hourly(series, hour_ts);

CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    kind   TEXT NOT NULL,
    ts     REAL NOT NULL,
    at     TEXT NOT NULL,
    fields TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_events_kind ON events(kind, ts);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS alerts (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    at      TEXT NOT NULL,
    type    TEXT NOT NULL,
    tier    TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    site    TEXT,
    room    TEXT,
    rupees  REAL,
    detail  TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_alerts_ts ON alerts(ts);
CREATE INDEX IF NOT EXISTS ix_alerts_tier ON alerts(tier, ts);

CREATE TABLE IF NOT EXISTS config (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS baselines (
    appliance  TEXT PRIMARY KEY,
    baseline   TEXT NOT NULL,
    updated_at TEXT
);
"""

_TABLES: Tuple[str, ...] = (
    "series_raw",
    "series_hourly",
    "events",
    "alerts",
    "config",
    "baselines",
)


# --------------------------------------------------------------------- codec


def _json_default(obj: Any) -> Any:
    """Encode the few non-JSON types config and event payloads really carry."""
    if isinstance(obj, datetime):
        # Tagged rather than bare, so ``get_config`` hands back a datetime and
        # not a string that looks like one. A caller doing arithmetic on the
        # value it stored should not have to remember which side of the disk
        # it is on.
        return {"__datetime__": obj.isoformat()}
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    raise TypeError(
        f"{type(obj).__name__} is not storable: the store keeps JSON-shaped "
        "values (str, int, float, bool, None, list, dict, datetime)"
    )


def _json_hook(mapping: Dict[str, Any]) -> Any:
    if len(mapping) == 1:
        tagged = mapping.get("__datetime__")
        if isinstance(tagged, str):
            return datetime.fromisoformat(tagged)
    return mapping


def _dumps(value: Any) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True, separators=(",", ":"))


def _loads(text: str) -> Any:
    return json.loads(text, object_hook=_json_hook)


def _canonical_tags(tags: Dict[str, Any]) -> str:
    """Stable text key for a tag set, so grouping and filtering agree.

    Sorted keys and no whitespace: ``{"room": "bed1"}`` written twice must
    produce byte-identical keys or rollup would split one series into two.
    """
    return _dumps({str(k): v for k, v in tags.items()})


# ----------------------------------------------------------------- time helpers


def _require_aware(at: datetime, what: str = "at") -> datetime:
    if not isinstance(at, datetime):
        raise TypeError(f"{what} must be a datetime, got {type(at).__name__}")
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(
            f"{what} must be timezone-aware -- a naive timestamp is ambiguous the "
            "moment anything compares it against another site's, and the hub's "
            "clock always knows its offset"
        )
    return at


def _epoch(at: datetime) -> float:
    return _require_aware(at).timestamp()


def _hour_start(at: datetime) -> datetime:
    """Start of the local clock hour containing ``at``.

    Buckets are aligned to the *local* hour, not to a UTC hour: IST is +05:30,
    so UTC-aligned buckets would start at :30 past every Indian hour and a
    "peak usage hour" report would be half an hour out of phase with the
    customer's own experience of their evening.
    """
    return _require_aware(at).replace(minute=0, second=0, microsecond=0)


def _finite(value: Any) -> float:
    """Coerce a sample to a finite float, or refuse it.

    Refusing is the point. ``sim.esphome_api.UNAVAILABLE`` raises on
    ``__float__``, and a NaN averages an entire hour into nothing -- both mean
    "no reading", and rule 5 says silence beats a wrong number. The caller must
    decide not to record, rather than record a hole.
    """
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TypeError(
            f"cannot record {value!r}: a series value must be a real number. "
            "An unavailable reading is not a value -- do not record it."
        ) from exc
    if not math.isfinite(number):
        raise ValueError(
            f"cannot record {value!r}: NaN and infinity poison every average "
            "computed from the hour they land in"
        )
    return number


class Store:
    """SQLite-backed history for one hub.

    Args:
        path: database file. ``None`` opens a private in-memory database, which
            is what tests and a factory-fresh hub use.
        raw_retention_days: how long full-resolution samples survive.
        hourly_retention_days: how long the hourly aggregates survive.
        event_retention_days: how long the event log survives.
        alert_retention_days: how long alert history survives.

    The connection is shared across threads under a lock: the hub's clock fires
    periodic work on its own thread while API state pushes arrive on another,
    and both write here.
    """

    def __init__(
        self,
        path: Optional[str] = None,
        *,
        raw_retention_days: float = RAW_RETENTION_DAYS,
        hourly_retention_days: float = HOURLY_RETENTION_DAYS,
        event_retention_days: float = EVENT_RETENTION_DAYS,
        alert_retention_days: float = ALERT_RETENTION_DAYS,
    ) -> None:
        self.path = path
        self.raw_retention_days = float(raw_retention_days)
        self.hourly_retention_days = float(hourly_retention_days)
        self.event_retention_days = float(event_retention_days)
        self.alert_retention_days = float(alert_retention_days)
        self._lock = threading.RLock()
        self._txn_depth = 0
        self._closed = False

        if path is not None:
            parent = Path(path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(
            path if path is not None else ":memory:",
            check_same_thread=False,
            isolation_level=None,  # autocommit; batches take an explicit BEGIN
        )
        self._conn.row_factory = sqlite3.Row
        self.journal_mode = self._configure()
        self._conn.executescript(_SCHEMA)
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _configure(self) -> str:
        conn = self._conn
        # auto_vacuum only takes effect on a database with no tables yet, so it
        # must be set before the schema script runs. Without it a hub that
        # prunes a million rows keeps the disk space forever.
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        # WAL lets the app read history while the metering writer is mid-insert;
        # NORMAL means we do not fsync on every sample, which is what kills SD
        # cards. A power cut can lose the last few seconds of samples, and a few
        # seconds of power readings is a price worth paying.
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        return str(mode)

    # ------------------------------------------------------------ time series

    def record(self, series: str, value: float, at: datetime, **tags: Any) -> None:
        """Append one sample.

        Args:
            series: dotted name, e.g. ``"energy.ac_power"``.
            value: a finite real number. An unavailable reading must not be
                recorded at all -- see :func:`_finite`.
            at: timezone-aware timestamp of the reading.
            **tags: free-form dimensions (``room="bed1"``, ``circuit="ac"``).
                Rolled up per distinct tag set, so a tag with high cardinality
                is a retention decision, not a labelling one.

        Raises:
            ValueError: naive ``at``, non-finite ``value``, or a reserved tag.
            TypeError: ``value`` is not a number.
        """
        self.record_many(series, [(at, value)], **tags)

    def record_many(
        self,
        series: str,
        points: Iterable[Tuple[datetime, float]],
        **tags: Any,
    ) -> int:
        """Append many samples of one series in a single transaction.

        Returns:
            How many samples were written.
        """
        bad = _RESERVED_TAGS.intersection(tags)
        if bad:
            raise ValueError(
                f"tag name(s) {sorted(bad)} collide with the row's own columns; "
                "rename the tag rather than letting it be silently dropped"
            )
        tag_key = _canonical_tags(tags)
        rows: List[Tuple[str, str, float, str, float, float, str]] = []
        for at, value in points:
            hour = _hour_start(at)
            rows.append(
                (
                    series,
                    tag_key,
                    _epoch(at),
                    at.isoformat(),
                    _finite(value),
                    hour.timestamp(),
                    hour.isoformat(),
                )
            )
        if not rows:
            return 0
        with self._write() as conn:
            conn.executemany(
                "INSERT INTO series_raw "
                "(series, tags, ts, at, value, hour_ts, hour_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def series(
        self,
        series: str,
        since: datetime,
        until: Optional[datetime] = None,
        **tags: Any,
    ) -> List[Tuple[datetime, float]]:
        """Points for one series between ``since`` and ``until``, oldest first.

        Raw samples are returned at full resolution while they survive; older
        stretches come back as one point per clock hour carrying that hour's
        mean, so a query spanning the retention boundary answers seamlessly and
        never returns the same reading twice. Use :meth:`hourly` when the mean
        is the wrong summary -- a peak, a total, a sample count.

        Args:
            series: series name.
            since: inclusive lower bound.
            until: inclusive upper bound; ``None`` means "up to the last sample".
            **tags: restrict to samples recorded with exactly these tags.
        """
        since_ts = _epoch(since)
        until_ts = _epoch(until) if until is not None else float("inf")
        tag_key = _canonical_tags(tags) if tags else None

        raw_sql = (
            "SELECT at, value, ts FROM series_raw "
            "WHERE series = ? AND rolled = 0 AND ts >= ? AND ts <= ?"
        )
        args: List[Any] = [series, since_ts, until_ts]
        if tag_key is not None:
            raw_sql += " AND tags = ?"
            args.append(tag_key)

        hourly_sql = (
            "SELECT hour_at AS at, total / n AS value, hour_ts AS ts "
            "FROM series_hourly WHERE series = ? AND hour_ts >= ? AND hour_ts <= ?"
        )
        hourly_args: List[Any] = [series, since_ts, until_ts]
        if tag_key is not None:
            hourly_sql += " AND tags = ?"
            hourly_args.append(tag_key)

        with self._lock:
            rows = self._conn.execute(
                f"SELECT at, value FROM ({raw_sql} UNION ALL {hourly_sql}) ORDER BY ts",
                args + hourly_args,
            ).fetchall()
        return [(datetime.fromisoformat(row["at"]), float(row["value"])) for row in rows]

    def hourly(
        self,
        series: str,
        since: datetime,
        until: Optional[datetime] = None,
        **tags: Any,
    ) -> List[Dict[str, Any]]:
        """Hourly aggregates over the whole span, oldest first.

        Buckets already collapsed by :meth:`rollup` are read from disk; the
        still-raw tail is aggregated on the fly and merged in, so the answer
        does not change shape at the fourteen-day boundary. Each entry has
        ``at`` (bucket start), ``series``, ``tags``, ``count``, ``sum``,
        ``min``, ``max`` and ``mean``.
        """
        since_ts = _epoch(since)
        until_ts = _epoch(until) if until is not None else float("inf")
        tag_key = _canonical_tags(tags) if tags else None

        stored_sql = (
            "SELECT series, tags, hour_ts, hour_at, n, total, min_value, max_value "
            "FROM series_hourly WHERE series = ? AND hour_ts >= ? AND hour_ts <= ?"
        )
        live_sql = (
            "SELECT series, tags, hour_ts, MIN(hour_at) AS hour_at, COUNT(*) AS n, "
            "SUM(value) AS total, MIN(value) AS min_value, MAX(value) AS max_value "
            "FROM series_raw WHERE series = ? AND rolled = 0 "
            "AND hour_ts >= ? AND hour_ts <= ?"
        )
        args: List[Any] = [series, since_ts, until_ts]
        live_args: List[Any] = [series, since_ts, until_ts]
        if tag_key is not None:
            stored_sql += " AND tags = ?"
            live_sql += " AND tags = ?"
            args.append(tag_key)
            live_args.append(tag_key)
        live_sql += " GROUP BY series, tags, hour_ts"

        merged: Dict[Tuple[str, float], Dict[str, Any]] = {}
        with self._lock:
            rows = list(self._conn.execute(stored_sql, args))
            rows += list(self._conn.execute(live_sql, live_args))
        for row in rows:
            key = (row["tags"], float(row["hour_ts"]))
            bucket = merged.get(key)
            if bucket is None:
                merged[key] = {
                    "series": row["series"],
                    "tags": _loads(row["tags"]),
                    "at": datetime.fromisoformat(row["hour_at"]),
                    "count": int(row["n"]),
                    "sum": float(row["total"]),
                    "min": float(row["min_value"]),
                    "max": float(row["max_value"]),
                }
            else:
                # A late-arriving sample lands in an hour that was already
                # collapsed; both halves are real and must add, not replace.
                bucket["count"] += int(row["n"])
                bucket["sum"] += float(row["total"])
                bucket["min"] = min(bucket["min"], float(row["min_value"]))
                bucket["max"] = max(bucket["max"], float(row["max_value"]))
        out = [merged[key] for key in sorted(merged, key=lambda k: (k[1], k[0]))]
        for bucket in out:
            bucket["mean"] = bucket["sum"] / bucket["count"]
        return out

    def latest(self, series: str, **tags: Any) -> Optional[Tuple[datetime, float]]:
        """Most recent full-resolution sample, or ``None`` if there is none."""
        sql = "SELECT at, value FROM series_raw WHERE series = ? AND rolled = 0"
        args: List[Any] = [series]
        if tags:
            sql += " AND tags = ?"
            args.append(_canonical_tags(tags))
        sql += " ORDER BY ts DESC LIMIT 1"
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        if row is None:
            return None
        return datetime.fromisoformat(row["at"]), float(row["value"])

    def series_names(self) -> List[str]:
        """Every series name the store knows about, raw or rolled up."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT series FROM series_raw UNION SELECT series FROM series_hourly "
                "ORDER BY series"
            ).fetchall()
        return [row["series"] for row in rows]

    # ------------------------------------------------------------- event log

    def log_event(self, kind: str, at: datetime, **fields: Any) -> None:
        """Record one discrete thing that happened.

        Args:
            kind: dotted event name, e.g. ``"presence.occupied"``.
            at: timezone-aware timestamp.
            **fields: JSON-shaped payload. ``kind``, ``at``, ``ts``, ``id`` and
                ``fields`` are the envelope and may not be reused as payload
                keys.
        """
        bad = _RESERVED_EVENT_FIELDS.intersection(fields)
        if bad:
            raise ValueError(
                f"event field name(s) {sorted(bad)} collide with the event "
                "envelope; rename them so the payload cannot shadow the record"
            )
        with self._write() as conn:
            conn.execute(
                "INSERT INTO events (kind, ts, at, fields) VALUES (?, ?, ?, ?)",
                (kind, _epoch(at), at.isoformat(), _dumps(fields)),
            )

    def events(
        self,
        kind: Optional[str] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Events, oldest first.

        Args:
            kind: exact event kind, or ``None`` for every kind.
            since: inclusive lower bound, or ``None`` for the beginning.
            until: inclusive upper bound, or ``None`` for now.
            limit: keep only the ``limit`` most recent matches -- still returned
                oldest first, so a caller can read a timeline forwards.

        Returns:
            One dict per event: ``id``, ``kind``, ``at`` (a datetime) and the
            payload fields flattened alongside them.
        """
        sql = "SELECT id, kind, at, fields FROM events WHERE 1 = 1"
        args: List[Any] = []
        if kind is not None:
            sql += " AND kind = ?"
            args.append(kind)
        if since is not None:
            sql += " AND ts >= ?"
            args.append(_epoch(since))
        if until is not None:
            sql += " AND ts <= ?"
            args.append(_epoch(until))
        if limit is not None:
            sql += " ORDER BY ts DESC, id DESC LIMIT ?"
            args.append(int(limit))
        else:
            sql += " ORDER BY ts, id"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        if limit is not None:
            rows = list(reversed(rows))
        out: List[Dict[str, Any]] = []
        for row in rows:
            record: Dict[str, Any] = {
                "id": int(row["id"]),
                "kind": row["kind"],
                "at": datetime.fromisoformat(row["at"]),
            }
            record.update(_loads(row["fields"]))
            out.append(record)
        return out

    # --------------------------------------------------------- alert history

    def log_alert(self, alert: Alert, at: Optional[datetime] = None) -> None:
        """Record an alert that policy has already accepted.

        ``notify`` writes here so the monthly cap can be counted from durable
        state: a hub that reboots on the 20th must not hand itself two fresh
        pushes for the rest of the month.

        Args:
            alert: the :class:`~veyviz_agent.types.Alert` that was raised.
            at: timestamp override; defaults to ``alert.at``, which the agent
                fills in from the injected clock.
        """
        when = at or alert.at
        if when is None:
            raise ValueError(
                "an alert must carry a timestamp before it is stored -- "
                "agent.raise_alert() stamps it from the injected clock"
            )
        detail = dict(getattr(alert, "detail", None) or {})
        tier = alert.tier.value if isinstance(alert.tier, AlertTier) else str(alert.tier)
        with self._write() as conn:
            conn.execute(
                "INSERT INTO alerts (ts, at, type, tier, message, site, room, "
                "rupees, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _epoch(when),
                    when.isoformat(),
                    alert.type,
                    tier,
                    alert.message,
                    alert.site,
                    alert.room,
                    alert.rupees,
                    _dumps(detail),
                ),
            )

    def alerts(
        self,
        *,
        tier: Optional[Any] = None,
        alert_type: Optional[str] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Alert history, oldest first, in the same dict shape as ``Alert.as_dict``."""
        sql, args = self._alert_filter(tier, alert_type, since, until)
        select = (
            "SELECT id, at, type, tier, message, site, room, rupees, detail "
            "FROM alerts WHERE " + sql
        )
        if limit is not None:
            select += " ORDER BY ts DESC, id DESC LIMIT ?"
            args = args + [int(limit)]
        else:
            select += " ORDER BY ts, id"
        with self._lock:
            rows = self._conn.execute(select, args).fetchall()
        if limit is not None:
            rows = list(reversed(rows))
        out: List[Dict[str, Any]] = []
        for row in rows:
            record: Dict[str, Any] = {
                "id": int(row["id"]),
                "type": row["type"],
                "tier": row["tier"],
                "message": row["message"],
                "at": datetime.fromisoformat(row["at"]),
            }
            for key in ("site", "room", "rupees"):
                if row[key] is not None:
                    record[key] = row[key]
            record.update(_loads(row["detail"]))
            out.append(record)
        return out

    def count_alerts(
        self,
        *,
        tier: Optional[Any] = None,
        alert_type: Optional[str] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
    ) -> int:
        """How many stored alerts match -- what the monthly push cap counts."""
        sql, args = self._alert_filter(tier, alert_type, since, until)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM alerts WHERE " + sql, args
            ).fetchone()
        return int(row["n"])

    @staticmethod
    def _alert_filter(
        tier: Optional[Any],
        alert_type: Optional[str],
        since: Optional[datetime],
        until: Optional[datetime],
    ) -> Tuple[str, List[Any]]:
        sql = "1 = 1"
        args: List[Any] = []
        if tier is not None:
            sql += " AND tier = ?"
            args.append(tier.value if isinstance(tier, AlertTier) else str(tier))
        if alert_type is not None:
            sql += " AND type = ?"
            args.append(alert_type)
        if since is not None:
            sql += " AND ts >= ?"
            args.append(_epoch(since))
        if until is not None:
            sql += " AND ts <= ?"
            args.append(_epoch(until))
        return sql, args

    # ---------------------------------------------------------------- config

    def put_config(self, key: str, value: Any) -> None:
        """Store one configuration value. Any JSON-shaped value, plus datetimes."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO config (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, _dumps(value)),
            )

    def get_config(self, key: str, default: Any = None) -> Any:
        """Read one configuration value, or ``default`` if it was never set."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM config WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return default
        return _loads(row["value"])

    def delete_config(self, key: str) -> bool:
        """Remove a configuration key. Returns whether anything was there."""
        with self._write() as conn:
            cursor = conn.execute("DELETE FROM config WHERE key = ?", (key,))
        return cursor.rowcount > 0

    def all_config(self) -> Dict[str, Any]:
        """Every configuration key and value."""
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM config").fetchall()
        return {row["key"]: _loads(row["value"]) for row in rows}

    # ------------------------------------------------------------- baselines

    def put_baseline(
        self,
        appliance: str,
        baseline: Dict[str, Any],
        at: Optional[datetime] = None,
    ) -> None:
        """Store the learned baseline for one appliance, replacing any previous.

        Args:
            appliance: registry key, e.g. ``"fridge"``.
            baseline: the learned figures -- duty cycle, startup spike, mean
                running watts, cycles per hour, and whatever else ``vitals``
                needs to compare against next week.
            at: when it was learned. Recorded so a stale baseline can be told
                from a current one after the hub has been off for a month.
        """
        if not isinstance(baseline, dict):
            raise TypeError(
                f"a baseline is a dict of learned figures, got {type(baseline).__name__}"
            )
        with self._write() as conn:
            conn.execute(
                "INSERT INTO baselines (appliance, baseline, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(appliance) DO UPDATE SET "
                "baseline = excluded.baseline, updated_at = excluded.updated_at",
                (
                    appliance,
                    _dumps(baseline),
                    at.isoformat() if at is not None else None,
                ),
            )

    def get_baseline(self, appliance: str) -> Optional[Dict[str, Any]]:
        """The stored baseline, or ``None`` if this appliance has none yet.

        ``None`` and ``{}`` are different answers: no baseline means "do not
        judge this appliance yet", and returning an empty dict would invite a
        comparison against zero.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT baseline FROM baselines WHERE appliance = ?", (appliance,)
            ).fetchone()
        if row is None:
            return None
        return _loads(row["baseline"])

    def baseline_updated_at(self, appliance: str) -> Optional[datetime]:
        """When this appliance's baseline was last written, if it is known."""
        with self._lock:
            row = self._conn.execute(
                "SELECT updated_at FROM baselines WHERE appliance = ?", (appliance,)
            ).fetchone()
        if row is None or row["updated_at"] is None:
            return None
        return datetime.fromisoformat(row["updated_at"])

    def baselines(self) -> Dict[str, Dict[str, Any]]:
        """Every stored baseline, keyed by appliance."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT appliance, baseline FROM baselines ORDER BY appliance"
            ).fetchall()
        return {row["appliance"]: _loads(row["baseline"]) for row in rows}

    # ------------------------------------------------------------- retention

    def rollup(self, now: datetime) -> int:
        """Collapse raw samples older than the raw horizon into hourly buckets.

        Only whole hours are collapsed -- a bucket is eligible when its *end* is
        past the cutoff -- so an hour is never half aggregated and half raw
        because maintenance happened to run at twenty past.

        Args:
            now: current time, from the injected clock.

        Returns:
            How many raw rows were folded into aggregates.
        """
        cutoff = _epoch(now) - self.raw_retention_days * 86400.0
        with self._write() as conn:
            conn.execute(
                "INSERT INTO series_hourly "
                "(series, tags, hour_ts, hour_at, n, total, min_value, max_value) "
                "SELECT series, tags, hour_ts, MIN(hour_at), COUNT(*), SUM(value), "
                "MIN(value), MAX(value) FROM series_raw "
                "WHERE rolled = 0 AND hour_ts + ? <= ? "
                "GROUP BY series, tags, hour_ts "
                "ON CONFLICT(series, tags, hour_ts) DO UPDATE SET "
                "n = n + excluded.n, total = total + excluded.total, "
                "min_value = MIN(min_value, excluded.min_value), "
                "max_value = MAX(max_value, excluded.max_value)",
                (_HOUR, cutoff),
            )
            cursor = conn.execute(
                "UPDATE series_raw SET rolled = 1 WHERE rolled = 0 AND hour_ts + ? <= ?",
                (_HOUR, cutoff),
            )
            return int(cursor.rowcount)

    def prune(self, now: datetime) -> int:
        """Delete history past its horizon.

        Raw samples are only deleted once :meth:`rollup` has accounted for them:
        the ``rolled = 1`` guard means a hub whose maintenance job never ran
        grows a large table rather than quietly throwing away the fortnight the
        customer is about to be billed for.

        Args:
            now: current time, from the injected clock.

        Returns:
            Total rows deleted across every table.
        """
        now_ts = _epoch(now)
        deleted = 0
        with self._write() as conn:
            deleted += conn.execute(
                "DELETE FROM series_raw WHERE rolled = 1 AND ts < ?",
                (now_ts - self.raw_retention_days * 86400.0,),
            ).rowcount
            deleted += conn.execute(
                "DELETE FROM series_hourly WHERE hour_ts < ?",
                (now_ts - self.hourly_retention_days * 86400.0,),
            ).rowcount
            deleted += conn.execute(
                "DELETE FROM events WHERE ts < ?",
                (now_ts - self.event_retention_days * 86400.0,),
            ).rowcount
            deleted += conn.execute(
                "DELETE FROM alerts WHERE ts < ?",
                (now_ts - self.alert_retention_days * 86400.0,),
            ).rowcount
            if deleted:
                # Hand the freed pages back to the filesystem a few at a time.
                # A full VACUUM would lock the database for seconds, which on a
                # hub means missing state pushes.
                conn.execute("PRAGMA incremental_vacuum")
        return deleted

    def maintain(self, now: datetime) -> Tuple[int, int]:
        """Run the nightly job: rollup then prune.

        Returns:
            ``(rows_collapsed, rows_deleted)``.
        """
        return self.rollup(now), self.prune(now)

    def row_counts(self) -> Dict[str, int]:
        """Rows per table -- what a retention test and a diagnostics page ask for."""
        with self._lock:
            return {
                table: int(
                    self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                )
                for table in _TABLES
            }

    def total_rows(self) -> int:
        """Every row in the database. The number retention exists to bound."""
        return sum(self.row_counts().values())

    # -------------------------------------------------------------- plumbing

    class _Write:
        """Context manager: exclusive lock plus one transaction.

        The lock is reentrant so that a public method may call another, and the
        depth counter keeps the *transaction* from nesting with it -- SQLite has
        no nested BEGIN, and an inner commit would publish an outer method's
        half-finished work.
        """

        __slots__ = ("_store",)

        def __init__(self, store: "Store") -> None:
            self._store = store

        def __enter__(self) -> sqlite3.Connection:
            store = self._store
            store._lock.acquire()
            if store._closed:
                store._lock.release()
                raise RuntimeError("store is closed")
            if store._txn_depth == 0:
                store._conn.execute("BEGIN IMMEDIATE")
            store._txn_depth += 1
            return store._conn

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            store = self._store
            try:
                store._txn_depth -= 1
                if store._txn_depth == 0:
                    if exc_type is None:
                        store._conn.execute("COMMIT")
                    else:
                        store._conn.execute("ROLLBACK")
            finally:
                store._lock.release()

    def _write(self) -> "Store._Write":
        return Store._Write(self)

    def close(self) -> None:
        """Close the database. Idempotent."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        where = self.path or ":memory:"
        return f"<Store {where} raw={self.raw_retention_days:g}d>"
