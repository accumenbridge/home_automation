"""Apply the ``NNN_*.sql`` files in this directory, once each, in order.

Alembic-style bookkeeping without Alembic's machinery: the schema is plain SQL
because the thing this phase has to get right -- ``FORCE ROW LEVEL SECURITY``,
policies with a ``TO`` clause, a ``SET ROLE`` so the tables have a non-superuser
owner -- is not expressible in an ORM's DDL layer, and a migration that is half
Python and half raw SQL is one where nobody can see the whole security story in
one place.

Applied versions are recorded in ``veyviz_schema_migrations`` together with the
SHA-256 of the file, so editing a migration that has already run is a loud error
rather than a schema that silently differs between two deployments.

Concurrency
-----------
Two test sessions bootstrapping two databases at the same moment is normal here,
so every step is written to survive the race:

* ``CREATE DATABASE`` tolerates the loser of a duplicate-name race.
* Each database's migrations are serialised behind a PostgreSQL advisory lock,
  so two processes pointed at the *same* database cannot interleave.
* Roles are cluster-wide and therefore outside that lock, so ``000_roles.sql``
  handles its own race internally (see the comments in that file), and the
  runner retries a migration once if it loses a deadlock to a concurrent
  bootstrap.

Command line
------------
::

    python3 -m cloud.migrations upgrade --url postgresql://...
    python3 -m cloud.migrations create --database veyviz --url postgresql://...
    python3 -m cloud.migrations drop   --database veyviz --url postgresql://...
    python3 -m cloud.migrations status --url postgresql://...
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import errors as pg_errors

_LOG = logging.getLogger("veyviz.cloud.migrations")

#: Where the ``NNN_name.sql`` files live -- this package's own directory.
MIGRATIONS_DIR: Final[Path] = Path(__file__).resolve().parent

#: Only files matching this are migrations. A stray ``scratch.sql`` is ignored
#: rather than applied in whatever order the filesystem felt like.
MIGRATION_PATTERN: Final[re.Pattern[str]] = re.compile(r"^(\d{3})_([a-z0-9_]+)\.sql$")

#: Bookkeeping table. Owned by whoever runs the migrations, not by the app role.
VERSION_TABLE: Final[str] = "veyviz_schema_migrations"

#: Key for ``pg_advisory_lock``. Any constant works; it only has to be the same
#: constant in every process that migrates this database.
ADVISORY_LOCK_KEY: Final[int] = 0x7645_7976  # "Veyv"

__all__ = [
    "Migration",
    "MigrationError",
    "MIGRATIONS_DIR",
    "VERSION_TABLE",
    "apply_migrations",
    "applied_versions",
    "create_database",
    "discover",
    "drop_database",
    "main",
    "to_libpq",
    "with_database",
]


class MigrationError(RuntimeError):
    """A migration could not be applied, or the recorded history is wrong."""


@dataclass(frozen=True)
class Migration:
    """One ``NNN_name.sql`` file."""

    version: str
    name: str
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def __str__(self) -> str:  # pragma: no cover - logging aid
        return f"{self.version}_{self.name}"


def discover(directory: Optional[Path] = None) -> List[Migration]:
    """Every migration in ``directory``, ordered by version."""
    root = directory or MIGRATIONS_DIR
    found: List[Migration] = []
    for path in sorted(root.iterdir()):
        match = MIGRATION_PATTERN.match(path.name)
        if match is None:
            continue
        found.append(Migration(version=match.group(1), name=match.group(2), path=path))
    versions = [migration.version for migration in found]
    if len(set(versions)) != len(versions):
        raise MigrationError(f"duplicate migration version in {root}: {versions}")
    return found


# --------------------------------------------------------------------- URLs


def to_libpq(url: str) -> str:
    """Strip a SQLAlchemy driver suffix so psycopg will accept the URL.

    ``postgresql+psycopg://...`` is a SQLAlchemy spelling; libpq only knows
    ``postgresql://...``. Callers hold one URL, not two.
    """
    scheme, netloc, path, query, fragment = urlsplit(url)
    if "+" in scheme:
        scheme = scheme.split("+", 1)[0]
    return urlunsplit((scheme, netloc, path, query, fragment))


def with_database(url: str, database: str) -> str:
    """The same URL pointed at a different database name."""
    scheme, netloc, _path, query, fragment = urlsplit(url)
    return urlunsplit((scheme, netloc, f"/{database}", query, fragment))


def database_name(url: str) -> str:
    return urlsplit(url).path.lstrip("/")


# ------------------------------------------------------------- create / drop


def create_database(admin_url: str, name: str, *, owner: Optional[str] = None) -> bool:
    """Create ``name``. Returns False if it already existed.

    ``admin_url`` must point at some *other* database on the same cluster --
    conventionally ``postgres`` -- because ``CREATE DATABASE`` cannot run from
    inside the database it is creating, nor inside a transaction.
    """
    statement = f'CREATE DATABASE "{name}"'
    if owner:
        statement += f' OWNER "{owner}"'
    with psycopg.connect(to_libpq(admin_url), autocommit=True) as connection:
        try:
            connection.execute(statement)  # type: ignore[arg-type]
        except pg_errors.DuplicateDatabase:
            return False
        except pg_errors.UniqueViolation:
            # Two processes raced on pg_database. The database exists, which is
            # all the caller wanted.
            return False
    return True


def drop_database(admin_url: str, name: str) -> bool:
    """Drop ``name``, evicting anything still connected. False if absent.

    ``WITH (FORCE)`` matters for a test suite: a session-scoped engine that was
    not disposed, or a psycopg connection a failing test never closed, would
    otherwise leave a database nobody can drop and a cluster that fills up over
    an afternoon of runs.
    """
    with psycopg.connect(to_libpq(admin_url), autocommit=True) as connection:
        try:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')  # type: ignore[arg-type]
        except pg_errors.InvalidCatalogName:  # pragma: no cover - IF EXISTS covers it
            return False
        except pg_errors.ObjectInUse:  # pragma: no cover - FORCE covers it
            return False
    return True


# ------------------------------------------------------------------- applying


def _ensure_version_table(connection: psycopg.Connection[Tuple[object, ...]]) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {VERSION_TABLE} (
            version    text PRIMARY KEY,
            name       text NOT NULL,
            checksum   text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
        """  # type: ignore[arg-type]
    )


def applied_versions(url: str) -> List[str]:
    """Versions already recorded in the target database, in order."""
    with psycopg.connect(to_libpq(url), autocommit=True) as connection:
        _ensure_version_table(connection)
        rows = connection.execute(
            f"SELECT version FROM {VERSION_TABLE} ORDER BY version"  # type: ignore[arg-type]
        ).fetchall()
    return [str(row[0]) for row in rows]


def apply_migrations(
    url: str,
    *,
    directory: Optional[Path] = None,
    attempts: int = 3,
) -> List[str]:
    """Apply every unapplied migration. Returns the versions applied now.

    Each file runs inside its own transaction, and the version row is written in
    that same transaction: a migration either happened and is recorded, or it did
    neither. There is no state in which the schema moved but the ledger did not.
    """
    migrations = discover(directory)
    for attempt in range(1, attempts + 1):
        try:
            return _apply_once(url, migrations)
        except (
            pg_errors.DeadlockDetected,
            pg_errors.UniqueViolation,
            # 'tuple concurrently updated' on a shared catalogue: two
            # bootstraps of two different databases touching the same role.
            pg_errors.InternalError_,
        ) as exc:
            # Only reachable when another process is bootstrapping the same
            # cluster-wide roles at the same moment. Backing off and re-reading
            # the ledger is the whole fix; the loser simply finds the work done.
            if attempt == attempts:
                raise MigrationError(f"migrations kept losing a race: {exc}") from exc
            _LOG.warning("migration race (%s); retrying", type(exc).__name__)
            # The one sanctioned sleep in cloud/. tools/check_no_wallclock.py
            # bans it here because a request handler that sleeps is a worker
            # nobody is being served by -- but this is not a request handler. It
            # is a deploy-time CLI whose only alternative to waiting is to spin
            # on a lock another process is holding, and the thing being waited
            # for (a concurrent bootstrap finishing) has no event to await.
            time.sleep(0.2 * attempt)  # noqa: wallclock
    raise AssertionError("unreachable")  # pragma: no cover


def _apply_once(url: str, migrations: Sequence[Migration]) -> List[str]:
    applied_now: List[str] = []
    with psycopg.connect(to_libpq(url)) as connection:
        connection.autocommit = True
        # Serialise concurrent migrators of *this* database. Released when the
        # session ends, including when it ends badly.
        connection.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
        try:
            _ensure_version_table(connection)
            ledger = {
                str(row[0]): str(row[1])
                for row in connection.execute(
                    f"SELECT version, checksum FROM {VERSION_TABLE}"  # type: ignore[arg-type]
                ).fetchall()
            }
            for migration in migrations:
                recorded = ledger.get(migration.version)
                if recorded is not None:
                    if recorded != migration.checksum:
                        raise MigrationError(
                            f"migration {migration} has changed since it was applied "
                            f"({recorded[:12]} -> {migration.checksum[:12]}). Write a "
                            f"new migration instead of editing an applied one."
                        )
                    continue
                _LOG.info("applying migration %s", migration)
                connection.autocommit = False
                try:
                    connection.execute(migration.sql)  # type: ignore[arg-type]
                    # RESET ROLE defensively: 001 sets it, and the ledger insert
                    # must be made by the migrating identity, not by the owner.
                    connection.execute("RESET ROLE")
                    connection.execute(
                        f"INSERT INTO {VERSION_TABLE} (version, name, checksum) "  # type: ignore[arg-type]
                        "VALUES (%s, %s, %s)",
                        (migration.version, migration.name, migration.checksum),
                    )
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
                finally:
                    connection.autocommit = True
                applied_now.append(migration.version)
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
    return applied_now


# ------------------------------------------------------------------ front door


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command-line entry point. Returns a process exit code."""
    parser = argparse.ArgumentParser(
        prog="python3 -m cloud.migrations",
        description="Create, migrate and drop the Veyviz cloud database.",
    )
    parser.add_argument(
        "command", choices=("upgrade", "create", "drop", "status"), help="what to do"
    )
    parser.add_argument(
        "--url",
        default=None,
        help=(
            "Superuser (or CREATEROLE) connection URL. Defaults to "
            "$VEYVIZ_PLATFORM_DATABASE_URL, then to the local development cluster."
        ),
    )
    parser.add_argument(
        "--database",
        default=None,
        help="Database name for create/drop. Defaults to the one named in --url.",
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    # Imported here rather than at module scope: the runner is usable with a bare
    # URL and no configured application engine, and importing db.py at the top
    # would make the CLI depend on SQLAlchemy being importable to print --help.
    from cloud.db import default_platform_url

    url = args.url or default_platform_url()
    name = args.database or database_name(url)
    admin_url = with_database(url, "postgres")

    try:
        if args.command == "create":
            created = create_database(admin_url, name)
            print(f"{'created' if created else 'already present'}: {name}")
            applied = apply_migrations(with_database(url, name))
            print(f"applied: {', '.join(applied) if applied else '(nothing new)'}")
        elif args.command == "drop":
            drop_database(admin_url, name)
            print(f"dropped: {name}")
        elif args.command == "upgrade":
            applied = apply_migrations(url)
            print(f"applied: {', '.join(applied) if applied else '(nothing new)'}")
        else:
            for version in applied_versions(url):
                print(version)
    except (MigrationError, psycopg.Error) as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    return 0
