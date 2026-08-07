"""Hub config backup, and -- the half that matters -- the restore.

THE SCENARIO THIS FILE IS FOR
-----------------------------
A hub is dead. It is in a house nine hundred kilometres from the nearest person
who has ever seen it. Somebody is standing in the hallway with a replacement box
in a carrier bag, on the phone to an installer who has thirty other jobs today.
Everything in this module is shaped by what that person can be asked to do, which
is: plug the box in, and run one command.

An untested backup is not a backup. ``test_backup_restores_to_a_replacement_hub``
takes a real config, kills the hub it came from, restores it onto a different box
with a different serial, and then asserts the replacement is genuinely configured
-- the devices are back, the cadence is back, the site is right, and the record of
what happened is queryable a year later.

THE HUB PUSHES; THE CLOUD NEVER PULLS
-------------------------------------
``hub/veyviz_agent/cloud.py`` connects outbound only, so "nightly backup" is a
job on the *hub's* side: it renders its own config and POSTs it. This service
receives, hashes, redacts and stores. There is no code here that reaches into a
house to fetch anything, because there is no path by which it could.

The consequence is a failure this module has to be honest about: a hub that stops
backing up looks exactly like a hub with an unchanged config. So
:func:`stale_backups` exists, and it is a *console* report rather than a customer
alert -- the customer's promise is that they are told when monitoring goes down
(``cloud/api/heartbeat.py``), and telling a household that their integrator's
backup job is behind would be noise on the same channel as "somebody is at your
door".

NOTHING SECRET IS STORED
------------------------
A hub's config contains the WiFi PSK, the MQTT password, whatever API token the
site uses. Storing those would put every credential of every house an integrator
owns in one table, so :func:`redact` strips them on the way in and leaves a
marker. The restore then *tells the installer which ones to type back in*, which
is the difference between a box that joins the network and a box that sits there
blinking while somebody drives back.

The marker matters as much as the redaction: a silently-dropped key would produce
a restore that looks complete and leaves a hub that cannot reach its own devices.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Dict,
    Final,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from cloud import db as db_module
from cloud.api.auth import Capability, Principal, requires, tenant_db
from cloud.api.ingest import HubRequest, hub_request, mint_hub_credential

_LOG = logging.getLogger("veyviz.cloud.backup")

__all__ = [
    "BackupRecord",
    "MAX_CONFIG_BYTES",
    "REDACTION_MARKER",
    "RestoreError",
    "RestoreResult",
    "SECRETISH",
    "STALE_AFTER_S",
    "UnknownBackup",
    "capture_backup",
    "config_for_hub",
    "latest_backup",
    "list_backups",
    "main",
    "prune_backups",
    "restore_point",
    "redact",
    "restore_hub_config",
    "router",
    "stale_backups",
]

#: What is left where a secret was. A marker rather than a deletion, so the
#: restore can name the settings a human must re-enter instead of handing back a
#: config that is quietly missing the thing that makes the house work.
REDACTION_MARKER: Final[str] = "__veyviz_redacted__"

#: Key names that look like credentials. Deliberately broad: over-redacting costs
#: an installer thirty seconds of typing, under-redacting puts a house's WiFi
#: password in a database that is backed up, replicated and read by support.
SECRETISH: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:password|passwd|passphrase|secret|token|credential|psk|preshared"
    r"|api[_-]?key|private[_-]?key|access[_-]?key|signing|salt"
    r"|(?:^|[_-])key(?:$|[_-])|[_-]key$|(?:^|[_-])otp(?:$|[_-]))"
)

#: A name that says it is public is taken at its word. Without this exception the
#: pattern above would strip a WireGuard *public* key -- which is not a secret,
#: is published to every peer, and whose loss would leave an installer re-typing
#: something that was never worth protecting. Broad redaction is the right
#: default; refusing to redact the word "public" is the one place it is worth
#: being precise.
PUBLIC_ENOUGH: Final[re.Pattern[str]] = re.compile(r"(?i)public")

#: A config document bigger than this is not a config document. The bound is on
#: the JSON we would store, and it exists so a broken hub cannot fill a table.
MAX_CONFIG_BYTES: Final[int] = 2 * 1024 * 1024

#: A hub that has not backed up in this long is behind. Two days rather than one:
#: a single missed night is a hub that was offline for an evening, and a report
#: that fires on that is a report an integrator stops reading.
STALE_AFTER_S: Final[int] = 2 * 24 * 3600

#: How many backups per hub :func:`prune_backups` keeps by default. Thirty
#: *distinct* configurations, not thirty nights -- a house whose config has not
#: changed since March keeps March.
DEFAULT_KEEP: Final[int] = 30


class RestoreError(RuntimeError):
    """A restore could not be performed as asked."""


class UnknownBackup(LookupError):
    """No backup with that id in this tenant -- including somebody else's."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ redaction


def redact(
    config: Mapping[str, Any], *, _path: Tuple[str, ...] = ()
) -> Tuple[Dict[str, Any], List[str]]:
    """Replace every credential-looking value with a marker. Returns both halves.

    Walks nested objects and arrays, because a hub's config is a tree and the
    WiFi PSK lives three levels down under ``network.wifi.password``. The paths
    come back in dotted form so the restore can print them to an installer
    verbatim: "this hub needs network.wifi.password".

    A key whose *name* looks secret is redacted whatever its value's type,
    including when the value is an object -- ``{"credentials": {...}}`` is not
    made safe by being a dict.
    """
    cleaned: Dict[str, Any] = {}
    redacted: List[str] = []
    for key, value in config.items():
        name = str(key)
        path = _path + (name,)
        dotted = ".".join(path)
        if SECRETISH.search(name) and not PUBLIC_ENOUGH.search(name):
            cleaned[name] = REDACTION_MARKER
            redacted.append(dotted)
            continue
        if isinstance(value, Mapping):
            child, child_paths = redact(value, _path=path)
            cleaned[name] = child
            redacted.extend(child_paths)
        elif isinstance(value, (list, tuple)):
            items: List[Any] = []
            for index, item in enumerate(value):
                if isinstance(item, Mapping):
                    child, child_paths = redact(item, _path=path + (str(index),))
                    items.append(child)
                    redacted.extend(child_paths)
                else:
                    items.append(item)
            cleaned[name] = items
        else:
            cleaned[name] = value
    return cleaned, redacted


def _canonical(config: Mapping[str, Any]) -> str:
    """Stable JSON, so two identical configs hash identically.

    ``sort_keys`` because a hub that renders its config with a different dict
    ordering has not changed anything, and a nightly job that produced a "change"
    every night would defeat both the pruning and the "unchanged" column.
    """
    return json.dumps(dict(config), sort_keys=True, separators=(",", ":"), default=str)


# -------------------------------------------------------------------- records


@dataclass(frozen=True)
class BackupRecord:
    """One stored config."""

    id: UUID
    hub_id: UUID
    taken_at: datetime
    source: str
    hub_serial: str
    hub_name: str
    site_id: UUID
    content_sha256: str
    byte_size: int
    device_count: int
    unchanged: bool
    redacted_paths: Tuple[str, ...] = ()
    firmware_version: Optional[str] = None
    agent_version: Optional[str] = None
    heartbeat_interval_s: int = 300
    config: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RestoreResult:
    """What a restore did, and what the installer still has to do.

    ``credential`` is populated only when the caller asked for one, and it is a
    plain dataclass field with no Pydantic model behind it -- the HTTP surface in
    this module has no response field it could be serialised into. That is the
    same rule ``mint_hub_credential`` follows in ``cloud/api/ingest.py``: the
    value is legitimate to hand over exactly once, and an endpoint that returned
    it would eventually be called twice.
    """

    restore_id: UUID
    backup_id: UUID
    source_hub_id: UUID
    target_hub_id: UUID
    target_serial: str
    devices_restored: int
    devices_deactivated: int
    config_sha256: str
    created_target: bool
    secrets_to_reenter: Tuple[str, ...] = ()
    credential: Optional[str] = None


# ------------------------------------------------------------------- capture


def capture_backup(
    session: Session,
    *,
    hub_id: UUID,
    config: Mapping[str, Any],
    taken_at: Optional[datetime] = None,
    source: str = "nightly",
) -> BackupRecord:
    """Store one config document for one hub. Redacts, hashes, and dedupes.

    The hub row is read first and *snapshotted* onto the backup: serial, name,
    site, versions and cadence. Joining back to ``hubs`` at restore time would
    mean a restore discovering, at the worst possible moment, that the row it
    needs was deactivated when the box died.

    Raises:
        RestoreError: the hub is not in this tenant, or the document is not an
            object, or it is too big to be a config.
    """
    at = _aware(taken_at or _utcnow())
    if not isinstance(config, Mapping):
        raise RestoreError("a hub config must be a JSON object")

    hub = session.execute(
        text(
            "SELECT id, site_id, name, serial, firmware_version, agent_version, "
            "heartbeat_interval_s FROM hubs WHERE id = :id"
        ),
        {"id": hub_id},
    ).first()
    if hub is None:
        raise RestoreError(f"no hub {hub_id} in this tenant")

    cleaned, redacted = redact(config)
    document = _canonical(cleaned)
    if len(document) > MAX_CONFIG_BYTES:
        raise RestoreError(
            f"config of {len(document)} bytes exceeds the {MAX_CONFIG_BYTES} byte limit"
        )
    digest = hashlib.sha256(document.encode("utf-8")).hexdigest()

    previous = session.execute(
        text(
            "SELECT content_sha256 FROM hub_config_backups WHERE hub_id = :hub_id "
            "ORDER BY taken_at DESC LIMIT 1"
        ),
        {"hub_id": hub_id},
    ).scalar()

    devices = config.get("devices")
    device_count = len(devices) if isinstance(devices, (list, tuple)) else 0

    row = session.execute(
        text(
            """
            INSERT INTO hub_config_backups
                (tenant_id, hub_id, taken_at, source, schema_version, hub_serial,
                 hub_name, site_id, firmware_version, agent_version,
                 heartbeat_interval_s, device_count, config, content_sha256,
                 byte_size, unchanged, redacted_paths, created_at)
            VALUES
                (veyviz_current_tenant(), :hub_id, :at, :source, 1, :serial,
                 :name, :site_id, :firmware, :agent, :interval, :device_count,
                 CAST(:config AS jsonb), :digest, :byte_size, :unchanged,
                 CAST(:redacted AS jsonb), :at)
            ON CONFLICT ON CONSTRAINT hub_config_backups_taken_key DO UPDATE SET
                config = EXCLUDED.config,
                content_sha256 = EXCLUDED.content_sha256,
                byte_size = EXCLUDED.byte_size,
                redacted_paths = EXCLUDED.redacted_paths,
                device_count = EXCLUDED.device_count
            RETURNING id
            """
        ),
        {
            "hub_id": hub_id,
            "at": at,
            "source": source,
            "serial": str(hub.serial),
            "name": str(hub.name),
            "site_id": hub.site_id,
            "firmware": hub.firmware_version,
            "agent": hub.agent_version,
            "interval": int(hub.heartbeat_interval_s),
            "device_count": device_count,
            "config": document,
            "digest": digest,
            "byte_size": len(document),
            "unchanged": previous == digest,
            "redacted": json.dumps(redacted),
        },
    ).one()

    _LOG.info(
        "backed up hub %s (%s): %d bytes, %d device(s), %d secret(s) redacted%s",
        hub_id,
        hub.serial,
        len(document),
        device_count,
        len(redacted),
        " (unchanged)" if previous == digest else "",
    )
    return BackupRecord(
        id=row.id,
        hub_id=hub_id,
        taken_at=at,
        source=source,
        hub_serial=str(hub.serial),
        hub_name=str(hub.name),
        site_id=hub.site_id,
        content_sha256=digest,
        byte_size=len(document),
        device_count=device_count,
        unchanged=previous == digest,
        redacted_paths=tuple(redacted),
        firmware_version=hub.firmware_version,
        agent_version=hub.agent_version,
        heartbeat_interval_s=int(hub.heartbeat_interval_s),
        config=cleaned,
    )


def prune_backups(
    session: Session, *, hub_id: UUID, keep: int = DEFAULT_KEEP
) -> int:
    """Keep the newest ``keep`` *distinct* configurations. Returns rows removed.

    Distinct rather than most-recent-N, because a house whose config has not
    changed since March would otherwise lose March by June -- and March is the
    version somebody wants when they say "it worked before the last visit".
    """
    removed = session.execute(
        text(
            """
            DELETE FROM hub_config_backups
             WHERE hub_id = :hub_id
               AND content_sha256 NOT IN (
                   SELECT content_sha256 FROM (
                       SELECT DISTINCT ON (content_sha256) content_sha256, taken_at
                         FROM hub_config_backups
                        WHERE hub_id = :hub_id
                        ORDER BY content_sha256, taken_at DESC
                   ) newest
                   ORDER BY newest.taken_at DESC
                   LIMIT :keep
               )
            """
        ),
        {"hub_id": hub_id, "keep": max(1, int(keep))},
    ).rowcount
    return int(removed)


# ------------------------------------------------------------------- reading


def _record(row: Any, *, with_config: bool = False) -> BackupRecord:
    return BackupRecord(
        id=row.id,
        hub_id=row.hub_id,
        taken_at=row.taken_at,
        source=str(row.source),
        hub_serial=str(row.hub_serial),
        hub_name=str(row.hub_name),
        site_id=row.site_id,
        content_sha256=str(row.content_sha256),
        byte_size=int(row.byte_size),
        device_count=int(row.device_count),
        unchanged=bool(row.unchanged),
        redacted_paths=tuple(row.redacted_paths or ()),
        firmware_version=row.firmware_version,
        agent_version=row.agent_version,
        heartbeat_interval_s=int(row.heartbeat_interval_s),
        config=dict(row.config or {}) if with_config else {},
    )

_COLUMNS: Final[str] = (
    "id, hub_id, taken_at, source, hub_serial, hub_name, site_id, "
    "content_sha256, byte_size, device_count, unchanged, redacted_paths, "
    "firmware_version, agent_version, heartbeat_interval_s, config"
)


def latest_backup(session: Session, hub_id: UUID) -> Optional[BackupRecord]:
    """The newest config on file for this hub, config document included."""
    row = session.execute(
        text(
            f"SELECT {_COLUMNS} FROM hub_config_backups WHERE hub_id = :hub_id "
            "ORDER BY taken_at DESC LIMIT 1"
        ),
        {"hub_id": hub_id},
    ).first()
    return _record(row, with_config=True) if row is not None else None


def list_backups(
    session: Session, *, hub_id: Optional[UUID] = None, limit: int = 100
) -> List[BackupRecord]:
    """This tenant's backups, newest first. No tenant predicate; see the policy."""
    rows = session.execute(
        text(
            f"SELECT {_COLUMNS} FROM hub_config_backups "
            "WHERE (CAST(:hub_id AS uuid) IS NULL OR hub_id = CAST(:hub_id AS uuid)) "
            "ORDER BY taken_at DESC LIMIT :limit"
        ),
        {"hub_id": hub_id, "limit": max(1, min(limit, 500))},
    ).all()
    return [_record(row) for row in rows]


def stale_backups(
    session: Session,
    *,
    now: Optional[datetime] = None,
    max_age_s: int = STALE_AFTER_S,
) -> List[Dict[str, Any]]:
    """Active hubs whose newest backup is older than ``max_age_s``, or absent.

    A hub that has *never* backed up is included, and is the interesting case: an
    install that was commissioned and never uploaded its config is a house whose
    replacement box would have nothing to restore, and treating "no backup yet"
    as healthy would hide exactly the situation this module exists for.
    """
    at = _aware(now or _utcnow())
    rows = session.execute(
        text(
            """
            SELECT h.id AS hub_id, h.serial, h.name, max(b.taken_at) AS last_backup_at
              FROM hubs h
              LEFT JOIN hub_config_backups b ON b.hub_id = h.id
             WHERE h.is_active
             GROUP BY h.id, h.serial, h.name
            HAVING max(b.taken_at) IS NULL OR max(b.taken_at) < :cutoff
             ORDER BY h.serial
            """
        ),
        {"cutoff": at - timedelta(seconds=max(1, int(max_age_s)))},
    ).all()
    return [dict(row._mapping) for row in rows]


def restore_point(session: Session, hub_id: UUID) -> Optional[BackupRecord]:
    """The config this hub should be running, from wherever that fact lives.

    Its own newest backup, if it has one. Otherwise the backup behind the most
    recent restore *onto* it -- which is the case that matters, because a
    replacement box has by definition never backed anything up. Reaching for the
    restore rather than manufacturing a backup row for the new hub is deliberate:
    the replacement genuinely has not uploaded a config yet, and
    :func:`stale_backups` should keep saying so until it does.
    """
    own = latest_backup(session, hub_id)
    if own is not None:
        return own
    row = session.execute(
        text(
            f"SELECT {_COLUMNS} FROM hub_config_backups b "
            "WHERE b.id = (SELECT r.backup_id FROM hub_restores r "
            "              WHERE r.target_hub_id = :hub_id "
            "              ORDER BY r.restored_at DESC LIMIT 1)"
        ),
        {"hub_id": hub_id},
    ).first()
    return _record(row, with_config=True) if row is not None else None


def config_for_hub(session: Session, hub_id: UUID) -> Optional[Dict[str, Any]]:
    """The config document a hub should be running, for the hub to pull.

    This is how a *replacement* box gets its configuration: it is plugged in,
    enrolled with the credential the restore minted, and asks for its own config
    on its own outbound connection. Nothing is pushed into the house.
    """
    record = restore_point(session, hub_id)
    return dict(record.config) if record is not None else None


# ------------------------------------------------------------------ the restore


def restore_hub_config(
    session: Session,
    *,
    backup_id: Optional[UUID] = None,
    source_hub_id: Optional[UUID] = None,
    target_hub_id: Optional[UUID] = None,
    target_serial: Optional[str] = None,
    target_name: Optional[str] = None,
    restored_by: Optional[UUID] = None,
    mint_credential: bool = False,
    note: Optional[str] = None,
    now: Optional[datetime] = None,
) -> RestoreResult:
    """Put a hub's configuration onto a replacement box. **One call.**

    Name the backup (or the dead hub, and the newest one is used) and the
    replacement (by id, or by the serial printed on the new box, which is created
    if this service has never seen it). Everything else follows:

    * the replacement lands on the **same site** as the original, taken from the
      backup's snapshot rather than from a hub row that may have been deactivated;
    * its name, heartbeat cadence and firmware version are restored;
    * the device inventory is rebuilt from the config document, matched on
      ``node_id`` -- the id the node answers to on the LAN, which survives the hub
      being replaced because it belongs to the node and not to the box;
    * devices the target had that the backup does not mention are **deactivated,
      not deleted**. A node that is still screwed to a wall did not stop existing
      because it fell out of a config file, and its history hangs off that row.
    * a ``hub_restores`` row records what was done, from which backup, by whom.

    ``mint_credential`` issues the replacement's agent credential and returns it
    **once**, in the result. No HTTP response model in this module carries it.

    Raises:
        UnknownBackup: no such backup in this tenant.
        RestoreError: nothing to restore, or a replacement that belongs to a
            different site -- moving a config between houses is not a restore, it
            is a mistake with somebody else's front door on the end of it.
    """
    at = _aware(now or _utcnow())

    if backup_id is not None:
        row = session.execute(
            text(f"SELECT {_COLUMNS} FROM hub_config_backups WHERE id = :id"),
            {"id": backup_id},
        ).first()
        if row is None:
            raise UnknownBackup(f"no backup {backup_id} in this tenant")
        backup = _record(row, with_config=True)
    elif source_hub_id is not None:
        found = latest_backup(session, source_hub_id)
        if found is None:
            raise RestoreError(
                f"hub {source_hub_id} has no backup to restore; there is nothing "
                "this service can do for that house from here"
            )
        backup = found
    else:
        raise RestoreError("name a backup or the hub whose config you want back")

    target, created = _resolve_target(
        session,
        backup=backup,
        target_hub_id=target_hub_id,
        target_serial=target_serial,
        target_name=target_name,
        at=at,
    )

    session.execute(
        text(
            """
            UPDATE hubs
               SET name = :name,
                   heartbeat_interval_s = :interval,
                   firmware_version = coalesce(:firmware, firmware_version),
                   is_active = true,
                   updated_at = :at
             WHERE id = :id
            """
        ),
        {
            "name": target_name or backup.hub_name,
            "interval": backup.heartbeat_interval_s,
            "firmware": backup.firmware_version,
            "at": at,
            "id": target,
        },
    )

    restored, deactivated = _restore_devices(
        session, hub_id=target, config=backup.config, at=at
    )

    restore_id: UUID = session.execute(
        text(
            """
            INSERT INTO hub_restores
                (tenant_id, backup_id, source_hub_id, target_hub_id, restored_at,
                 restored_by, devices_restored, config_sha256, credential_reissued,
                 secrets_to_reenter, note, created_at)
            VALUES
                (veyviz_current_tenant(), :backup_id, :source_hub_id,
                 :target_hub_id, :at, :restored_by, :devices, :digest,
                 :credential, CAST(:secrets AS jsonb), :note, :at)
            RETURNING id
            """
        ),
        {
            "backup_id": backup.id,
            "source_hub_id": backup.hub_id,
            "target_hub_id": target,
            "at": at,
            "restored_by": restored_by,
            "devices": restored,
            "digest": backup.content_sha256,
            "credential": mint_credential,
            "secrets": json.dumps(list(backup.redacted_paths)),
            "note": note,
        },
    ).one().id

    credential: Optional[str] = None
    if mint_credential:
        credential = mint_hub_credential(session, target, now=at)

    serial = session.execute(
        text("SELECT serial FROM hubs WHERE id = :id"), {"id": target}
    ).scalar_one()

    _LOG.warning(
        "restored backup %s of hub %s onto hub %s (%s): %d device(s) back, "
        "%d deactivated, %d secret(s) must be re-entered",
        backup.id,
        backup.hub_id,
        target,
        serial,
        restored,
        deactivated,
        len(backup.redacted_paths),
    )
    return RestoreResult(
        restore_id=restore_id,
        backup_id=backup.id,
        source_hub_id=backup.hub_id,
        target_hub_id=target,
        target_serial=str(serial),
        devices_restored=restored,
        devices_deactivated=deactivated,
        config_sha256=backup.content_sha256,
        created_target=created,
        secrets_to_reenter=backup.redacted_paths,
        credential=credential,
    )


def _resolve_target(
    session: Session,
    *,
    backup: BackupRecord,
    target_hub_id: Optional[UUID],
    target_serial: Optional[str],
    target_name: Optional[str],
    at: datetime,
) -> Tuple[UUID, bool]:
    """Find or create the box the config is going onto. Returns (id, created)."""
    if target_hub_id is not None:
        row = session.execute(
            text("SELECT id, site_id FROM hubs WHERE id = :id"), {"id": target_hub_id}
        ).first()
        if row is None:
            raise RestoreError(f"no hub {target_hub_id} in this tenant")
        if row.site_id != backup.site_id:
            raise RestoreError(
                "the replacement hub is on a different site from the backup; a "
                "config belongs to a house, not to a box"
            )
        return row.id, False

    if not target_serial:
        # No replacement named: put it back on the box it came from. That is the
        # SD-card-reflash case, and it is a restore rather than a replacement.
        return backup.hub_id, False

    row = session.execute(
        text("SELECT id, site_id FROM hubs WHERE serial = :serial"),
        {"serial": target_serial},
    ).first()
    if row is not None:
        if row.site_id != backup.site_id:
            raise RestoreError(
                f"hub {target_serial} is on a different site from the backup; a "
                "config belongs to a house, not to a box"
            )
        return row.id, False

    created: UUID = session.execute(
        text(
            """
            INSERT INTO hubs
                (tenant_id, site_id, name, serial, heartbeat_interval_s,
                 firmware_version, is_active, created_at, updated_at)
            VALUES
                (veyviz_current_tenant(), :site_id, :name, :serial, :interval,
                 :firmware, true, :at, :at)
            RETURNING id
            """
        ),
        {
            "site_id": backup.site_id,
            "name": target_name or backup.hub_name,
            "serial": target_serial,
            "interval": backup.heartbeat_interval_s,
            "firmware": backup.firmware_version,
            "at": at,
        },
    ).one().id
    return created, True


def _restore_devices(
    session: Session,
    *,
    hub_id: UUID,
    config: Mapping[str, Any],
    at: datetime,
) -> Tuple[int, int]:
    """Rebuild the device inventory from the config. Returns (restored, deactivated).

    Matched on ``node_id`` because that is the name the node answers to on the
    LAN. It belongs to the node, not to the hub, so it is the one identifier that
    survives the box in the cupboard being swapped -- which is the entire premise
    of this function.
    """
    entries = config.get("devices")
    if not isinstance(entries, (list, tuple)):
        entries = ()

    wanted: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        node_id = entry.get("node_id") or entry.get("id")
        if not isinstance(node_id, str) or not node_id:
            continue
        wanted[node_id] = {
            "node_id": node_id,
            "kind": str(entry.get("kind") or "unknown"),
            "name": str(entry.get("name") or node_id),
        }

    for entry in wanted.values():
        session.execute(
            text(
                """
                INSERT INTO devices
                    (tenant_id, hub_id, node_id, kind, name, is_active,
                     created_at, updated_at)
                VALUES
                    (veyviz_current_tenant(), :hub_id, :node_id, :kind, :name,
                     true, :at, :at)
                ON CONFLICT ON CONSTRAINT devices_hub_node_key DO UPDATE SET
                    kind = EXCLUDED.kind,
                    name = EXCLUDED.name,
                    is_active = true,
                    updated_at = EXCLUDED.updated_at
                """
            ),
            {
                "hub_id": hub_id,
                "node_id": entry["node_id"],
                "kind": entry["kind"],
                "name": entry["name"],
                "at": at,
            },
        )

    deactivated = session.execute(
        text(
            "UPDATE devices SET is_active = false, updated_at = :at "
            "WHERE hub_id = :hub_id AND is_active "
            "AND NOT (node_id = ANY(CAST(:keep AS text[])))"
        ),
        {"hub_id": hub_id, "keep": list(wanted) or [""], "at": at},
    ).rowcount
    return len(wanted), int(deactivated)


# -------------------------------------------------------------------- the API


class BackupIn(BaseModel):
    """What a hub POSTs on its nightly run."""

    model_config = ConfigDict(extra="forbid")

    config: Dict[str, Any] = Field(default_factory=dict)
    taken_at: Optional[datetime] = None
    source: str = "nightly"


class BackupAck(BaseModel):
    """Inert. The hub reads the status code; this is what a human with curl sees.

    ``redacted`` is the count and ``redacted_paths`` the names -- the hub is
    entitled to know which of its own settings this service refused to keep, so
    that an operator is never surprised by what a restore cannot give back.
    """

    id: UUID
    taken_at: datetime
    content_sha256: str
    byte_size: int
    device_count: int
    unchanged: bool
    redacted: int = 0
    redacted_paths: List[str] = Field(default_factory=list)


class BackupOut(BaseModel):
    id: UUID
    hub_id: UUID
    taken_at: datetime
    source: str
    hub_serial: str
    hub_name: str
    content_sha256: str
    byte_size: int
    device_count: int
    unchanged: bool
    firmware_version: Optional[str] = None
    redacted_paths: List[str] = Field(default_factory=list)


class RestoreIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The replacement box, by the serial printed on it. Created if unknown.
    target_serial: Optional[str] = None
    target_hub_id: Optional[UUID] = None
    target_name: Optional[str] = None
    note: Optional[str] = None


class RestoreOut(BaseModel):
    """The receipt. **There is deliberately no credential field.**

    A hub's agent credential is handed over exactly once, and an endpoint that
    returned it would eventually be called twice -- by a retry, by a refresh, by
    somebody debugging -- and the second call is the one that ends up in a log
    aggregator. The replacement's credential is minted by the installer's
    provisioning tooling through ``mint_hub_credential``, exactly as it is at
    first commissioning, or by the one-command CLI at the bottom of this file.
    """

    restore_id: UUID
    backup_id: UUID
    source_hub_id: UUID
    target_hub_id: UUID
    target_serial: str
    devices_restored: int
    devices_deactivated: int
    created_target: bool
    config_sha256: str
    secrets_to_reenter: List[str] = Field(default_factory=list)


class StaleOut(BaseModel):
    hub_id: UUID
    serial: str
    name: str
    last_backup_at: Optional[datetime] = None


class ConfigOut(BaseModel):
    """A replacement box collecting its own configuration, on its own connection."""

    hub_id: UUID
    config: Dict[str, Any] = Field(default_factory=dict)
    content_sha256: Optional[str] = None
    taken_at: Optional[datetime] = None
    secrets_to_reenter: List[str] = Field(default_factory=list)


router = APIRouter(prefix="/v1/backups", tags=["backup"])


@router.post("", response_model=BackupAck, status_code=status.HTTP_201_CREATED)
def post_backup(
    body: BackupIn, context: HubRequest = Depends(hub_request)
) -> BackupAck:
    """**Pushed by the hub**, nightly. Its own config, its own connection."""
    try:
        record = capture_backup(
            context.session,
            hub_id=context.identity.hub_id,
            config=body.config,
            taken_at=body.taken_at,
            source=body.source if body.source in ("nightly", "manual") else "nightly",
        )
    except RestoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return BackupAck(
        id=record.id,
        taken_at=record.taken_at,
        content_sha256=record.content_sha256,
        byte_size=record.byte_size,
        device_count=record.device_count,
        unchanged=record.unchanged,
        redacted=len(record.redacted_paths),
        redacted_paths=list(record.redacted_paths),
    )


@router.get("/config", response_model=ConfigOut)
def get_config(context: HubRequest = Depends(hub_request)) -> ConfigOut:
    """**Pulled by the hub.** The configuration this box should be running.

    How a replacement gets set up without anybody reaching into the house: the
    installer runs the restore, the new box is enrolled, and it asks for its own
    config on its own outbound connection. There is no hub id parameter, so a hub
    cannot ask for anybody else's.
    """
    hub_id = context.identity.hub_id
    backup = restore_point(context.session, hub_id)
    if backup is None:
        return ConfigOut(hub_id=hub_id)
    return ConfigOut(
        hub_id=hub_id,
        config=dict(backup.config),
        content_sha256=backup.content_sha256,
        taken_at=backup.taken_at,
        secrets_to_reenter=list(backup.redacted_paths),
    )


@router.get("", response_model=List[BackupOut])
def read_backups(
    hub_id: Optional[UUID] = None,
    limit: int = 100,
    principal: Principal = Depends(requires(Capability.READ_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[BackupOut]:
    return [
        BackupOut(
            id=record.id,
            hub_id=record.hub_id,
            taken_at=record.taken_at,
            source=record.source,
            hub_serial=record.hub_serial,
            hub_name=record.hub_name,
            content_sha256=record.content_sha256,
            byte_size=record.byte_size,
            device_count=record.device_count,
            unchanged=record.unchanged,
            firmware_version=record.firmware_version,
            redacted_paths=list(record.redacted_paths),
        )
        for record in list_backups(session, hub_id=hub_id, limit=limit)
    ]


@router.get("/stale", response_model=List[StaleOut])
def read_stale(
    principal: Principal = Depends(requires(Capability.READ_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[StaleOut]:
    """Hubs whose config has not reached us lately. The integrator's screen."""
    return [StaleOut(**row) for row in stale_backups(session)]


@router.post("/{backup_id}/restore", response_model=RestoreOut)
def post_restore(
    backup_id: UUID,
    body: RestoreIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> RestoreOut:
    """Restore a stored config onto a replacement box.

    No credential comes back; see :class:`RestoreOut`. A restore performed from
    the console is followed by the ordinary enrolment step, which is the same
    step a brand-new hub goes through and the same one an installer already knows.
    """
    try:
        result = restore_hub_config(
            session,
            backup_id=backup_id,
            target_hub_id=body.target_hub_id,
            target_serial=body.target_serial,
            target_name=body.target_name,
            restored_by=principal.user_id,
            note=body.note,
        )
    except UnknownBackup as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no such backup"
        ) from exc
    except RestoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RestoreOut(
        restore_id=result.restore_id,
        backup_id=result.backup_id,
        source_hub_id=result.source_hub_id,
        target_hub_id=result.target_hub_id,
        target_serial=result.target_serial,
        devices_restored=result.devices_restored,
        devices_deactivated=result.devices_deactivated,
        created_target=result.created_target,
        config_sha256=result.config_sha256,
        secrets_to_reenter=list(result.secrets_to_reenter),
    )


# ------------------------------------------------------------- the one command
#
# ::
#
#     python3 -m cloud.api.backup restore --tenant acme \
#         --replacing acme-hub-0001 --onto acme-hub-077
#
# That is the whole procedure for a dead hub. It resolves the integrator by the
# slug on the van, finds the newest backup of the box that died, builds the
# replacement, restores the device inventory, mints the new credential and prints
# it once together with the list of secrets the installer must type back in.


def _tenant_id_for_slug(slug: str) -> UUID:
    """Resolve an integrator by slug, through the public branding table.

    ``tenant_branding`` is readable without a tenant context by design -- it is
    what a login screen renders before anybody has authenticated -- so this needs
    no privileged connection and no tenant it does not have yet.
    """
    with db_module.platform_connection() as connection:
        row = connection.execute(
            text("SELECT tenant_id FROM tenant_branding WHERE slug = :slug"),
            {"slug": slug},
        ).first()
    if row is None:
        raise SystemExit(f"no integrator with slug {slug!r}")
    return row.tenant_id


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command-line entry point. Returns a process exit code."""
    parser = argparse.ArgumentParser(
        prog="python3 -m cloud.api.backup",
        description="Restore a Veyviz hub's configuration onto a replacement box.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    restore = sub.add_parser("restore", help="restore a config onto a replacement hub")
    restore.add_argument("--tenant", required=True, help="the integrator's slug")
    restore.add_argument(
        "--replacing", required=True, help="serial of the hub that died"
    )
    restore.add_argument(
        "--onto",
        default=None,
        help="serial of the replacement box. Omit to restore onto the same hub.",
    )
    restore.add_argument("--name", default=None, help="name for the replacement")
    restore.add_argument(
        "--no-credential",
        action="store_true",
        help="do not mint a new agent credential (the box already has one)",
    )

    listing = sub.add_parser("list", help="list a hub's backups")
    listing.add_argument("--tenant", required=True)
    listing.add_argument("--serial", required=True)

    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    tenant_id = _tenant_id_for_slug(args.tenant)

    if args.command == "list":
        with db_module.tenant_session(tenant_id) as session:
            hub_id = session.execute(
                text("SELECT id FROM hubs WHERE serial = :serial"),
                {"serial": args.serial},
            ).scalar()
            if hub_id is None:
                print(f"no hub {args.serial!r} in {args.tenant}", file=sys.stderr)
                return 1
            for record in list_backups(session, hub_id=hub_id):
                marker = " (unchanged)" if record.unchanged else ""
                print(
                    f"{record.taken_at.isoformat(timespec='seconds')}  "
                    f"{record.content_sha256[:12]}  {record.device_count} device(s)"
                    f"{marker}"
                )
        return 0

    with db_module.tenant_session(tenant_id) as session:
        source = session.execute(
            text("SELECT id FROM hubs WHERE serial = :serial"),
            {"serial": args.replacing},
        ).scalar()
        if source is None:
            print(f"no hub {args.replacing!r} in {args.tenant}", file=sys.stderr)
            return 1
        try:
            result = restore_hub_config(
                session,
                source_hub_id=source,
                target_serial=args.onto,
                target_name=args.name,
                mint_credential=not args.no_credential,
                note=f"restored by the CLI, replacing {args.replacing}",
            )
        except (RestoreError, UnknownBackup) as exc:
            print(f"restore failed: {exc}", file=sys.stderr)
            return 1

    print(f"restored onto hub {result.target_serial} ({result.target_hub_id})")
    print(f"  from backup   {result.backup_id} ({result.config_sha256[:12]})")
    print(f"  devices back  {result.devices_restored}")
    if result.devices_deactivated:
        print(f"  deactivated   {result.devices_deactivated} device(s) not in the backup")
    if result.secrets_to_reenter:
        print("  RE-ENTER BY HAND -- these were never stored:")
        for path in result.secrets_to_reenter:
            print(f"      {path}")
    if result.credential:
        print("  agent credential (shown once, it is not stored anywhere):")
        print(f"      {result.credential}")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
