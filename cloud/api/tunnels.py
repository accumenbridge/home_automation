"""The WireGuard registry: who may reach a house, and how that stops being true.

WHAT THIS IS, AND WHY IT IS NOT AN INBOUND PATH
-----------------------------------------------
No port is opened in anybody's house. A hub peer dials **out** to the
concentrator and holds the tunnel from its own side, exactly as it holds its
HTTPS connection; a technician dials out to the same concentrator; the two meet
in the middle. There is no port forward, no NAT rule, and nothing in this service
that initiates a connection towards a home. A hub that has not dialled out is a
hub nobody can reach, including us -- which is the correct behaviour and not a
limitation to be worked around later.

Nor is the tunnel a control path. What travels it is a human at a keyboard
reaching the hub's *own* local interface, and the hub is the authority for
everything that switches. This service carries packets and identity; it never
originates a command. There is no endpoint in this module that actuates
anything: ``test_nothing_in_the_tunnel_surface_reaches_through_the_tunnel``
walks the routes, and ``test_no_fleet_endpoint_can_actuate_a_load`` in
``cloud/tests/test_fleet.py`` walks this module's response models with the rest
of the operational surface.

THE REGISTRY HOLDS PUBLIC KEYS. FULL STOP.
------------------------------------------
A WireGuard identity is a keypair, and the private half is generated on the
machine that will use it and never travels. This table stores the public half and
a grant. There is no ``private_key`` column, no ``preshared_key`` column and no
config blob -- a registry that held private keys would be one row whose leak opens
every house an integrator owns.
``test_the_tunnel_registry_holds_no_private_keys`` enumerates the columns, so a
later addition fails the suite the way ``tenant_branding``'s column test does.

REVOCATION IS IMMEDIATE, AND THE DATABASE IS WHY
-------------------------------------------------
This is the requirement the module exists for: **revoking a technician's
credential takes effect immediately, not at the next renewal.**

The mechanism is the one ``role_assignments`` already uses for an expired guest.
``tunnel_peers`` carries ``valid_from`` / ``valid_until`` / ``revoked_at``, and
its SELECT policy for ``veyviz_app`` carries ``veyviz_window_is_open(...)``. So a
revoked or expired peer is **not a row this service can see**. Every
authorisation answer, every generated concentrator configuration and every
attempt to open a session reads through that policy, which means all three change
in the same instant ``revoked_at`` is written -- in whichever transaction asks
next, with no sweeper, no renewal cycle, no config-regeneration job and no cache
to invalidate in between.

There is no code path in this module that could get it wrong, because there is no
code path in this module that checks a date.

Two consequences worth knowing before reading the code:

* **Revocation is written on the admin connection.** PostgreSQL checks an updated
  row against the table's SELECT policies as well as the UPDATE policy's WITH
  CHECK, so a role that cannot see a revoked peer cannot be the role that
  revokes one. ``veyviz_admin_app`` is scoped to the same tenant by the same GUC
  and is not more powerful in any other way. The long version of this is on
  ``tenant_admin_session`` in ``cloud/api/auth.py``.
* **Address allocation asks both connections.** A revoked peer's tunnel address
  must not be handed straight to somebody else while packets, firewall logs and
  a support ticket still refer to it -- and the app role deliberately cannot see
  revoked peers. But the admin connection is a separate transaction and cannot
  see rows this one has just written, so neither view is complete on its own and
  :func:`_allocate_address` unions them.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Final, List, Optional, Tuple
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.orm import Session

from cloud import db as db_module
from cloud.api.auth import (
    Capability,
    Principal,
    requires,
    tenant_admin_session,
    tenant_db,
)

_LOG = logging.getLogger("veyviz.cloud.tunnels")

__all__ = [
    "AuthorizationResult",
    "DEFAULT_TECHNICIAN_WINDOW",
    "MAX_TECHNICIAN_WINDOW",
    "PeerRecord",
    "TUNNEL_ROLES",
    "TunnelError",
    "UnknownNetwork",
    "UnknownPeer",
    "WG_PUBLIC_KEY",
    "authorize_peer",
    "authorized_peers",
    "close_session",
    "create_network",
    "enrol_hub_peer",
    "issue_technician_credential",
    "list_networks",
    "list_peers",
    "list_sessions",
    "open_support_session",
    "render_wireguard_config",
    "revoke_peer",
    "router",
]

#: 32 bytes, base64. Catches the paste that put a fingerprint, an SSH key or --
#: the one that matters -- a *private* key into a column named ``public_key``.
#: The same pattern is a CHECK constraint in the migration; it is here as well so
#: the error a caller gets names the field rather than a constraint.
WG_PUBLIC_KEY: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9+/]{43}=$")

#: Roles whose holder may be given a tunnel credential. Both reach across an
#: integrator's customers, and both are handed out only by a TenantAdmin
#: (``GRANTABLE_BY`` in ``cloud/api/auth.py``), so the person on the other end of
#: a tunnel is always somebody the integrator's own admin vouched for.
TUNNEL_ROLES: Final[Tuple[str, ...]] = ("technician", "installer")

#: How long a technician credential lasts when nobody says. One working day: a
#: support visit is a day's work, and a credential that outlives the job is the
#: one still on a laptop when the laptop is sold.
DEFAULT_TECHNICIAN_WINDOW: Final[timedelta] = timedelta(hours=12)

#: The longest window anybody may ask for. Thirty days, and the bound exists
#: because "just make it a year" is what gets typed at 6pm on a Friday.
MAX_TECHNICIAN_WINDOW: Final[timedelta] = timedelta(days=30)


class TunnelError(RuntimeError):
    """A tunnel operation was refused."""


class UnknownNetwork(LookupError):
    """No such concentrator in this tenant."""


class UnknownPeer(LookupError):
    """No such peer in this tenant -- or one whose window has closed.

    The two are indistinguishable from outside on purpose. A revoked credential
    is not a row this connection can see, so "revoked" and "never existed" are
    the same answer, arrived at by the same mechanism.
    """


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _check_key(public_key: str) -> str:
    if not WG_PUBLIC_KEY.match(public_key or ""):
        raise TunnelError(
            "that is not a WireGuard public key (32 bytes, base64, 44 characters "
            "ending in '='). If it is longer, it is probably a private key and it "
            "must not leave the machine that generated it."
        )
    return public_key


# --------------------------------------------------------------------- records


@dataclass(frozen=True)
class PeerRecord:
    """One enrolled public key and the window it is good for."""

    id: UUID
    network_id: UUID
    peer_kind: str
    label: str
    public_key: str
    assigned_ip: str
    valid_from: datetime
    valid_until: Optional[datetime]
    hub_id: Optional[UUID] = None
    user_id: Optional[UUID] = None
    last_handshake_at: Optional[datetime] = None


@dataclass(frozen=True)
class AuthorizationResult:
    """May this key carry traffic on this network right now?

    ``allowed`` is False for a key that was never enrolled, for one whose window
    has not opened, for one whose window has closed and for one that was revoked
    thirty milliseconds ago. All four are the same answer for the same reason:
    the row is not visible to this connection.
    """

    allowed: bool
    reason: str
    peer: Optional[PeerRecord] = None


# -------------------------------------------------------------------- networks


def create_network(
    session: Session,
    *,
    name: str,
    endpoint_host: str,
    public_key: str,
    address_range: str,
    endpoint_port: int = 51820,
    now: Optional[datetime] = None,
) -> UUID:
    """Register a concentrator. Returns its id.

    ``address_range`` is the CIDR the peers are numbered out of, and it is parsed
    here rather than trusted, because an unparseable range would only be
    discovered by the first enrolment -- which is the moment somebody is standing
    in front of a customer.
    """
    _check_key(public_key)
    try:
        ipaddress.ip_network(address_range, strict=False)
    except ValueError as exc:
        raise TunnelError(f"{address_range!r} is not a network: {exc}") from exc
    at = _aware(now or _utcnow())
    row = session.execute(
        text(
            """
            INSERT INTO tunnel_networks
                (tenant_id, name, endpoint_host, endpoint_port, public_key,
                 address_range, created_at, updated_at)
            VALUES
                (veyviz_current_tenant(), :name, :host, :port, :public_key,
                 :address_range, :at, :at)
            RETURNING id
            """
        ),
        {
            "name": name,
            "host": endpoint_host,
            "port": int(endpoint_port),
            "public_key": public_key,
            "address_range": address_range,
            "at": at,
        },
    ).one()
    return row.id


def list_networks(session: Session) -> List[Dict[str, Any]]:
    rows = session.execute(
        text(
            "SELECT id, name, endpoint_host, endpoint_port, public_key, "
            "address_range, config_serial, is_active FROM tunnel_networks "
            "ORDER BY name"
        )
    ).all()
    return [dict(row._mapping) for row in rows]


def _bump_serial(session: Session, network_id: UUID) -> None:
    """Tell the concentrator its peer set changed.

    A hint, not the enforcement. Even a concentrator that never re-read would be
    denied by :func:`authorize_peer`, because the decision reads the same policy
    that hides the revoked row. The serial exists so the data plane catches up in
    seconds rather than at the next scheduled push.
    """
    session.execute(
        text(
            "UPDATE tunnel_networks SET config_serial = config_serial + 1, "
            "updated_at = now() WHERE id = :id"
        ),
        {"id": network_id},
    )


def _allocate_address(session: Session, network_id: UUID) -> str:
    """The lowest free host address in the network's range.

    THE TAKEN SET IS THE UNION OF TWO PARTIAL VIEWS, AND BOTH HALVES MATTER
    ----------------------------------------------------------------------
    Neither connection can see the whole picture, and using either one alone
    produces a collision that only shows up under load or after a revocation:

    * The **app** connection sees rows this transaction has just inserted and
      not yet committed -- enrolling a hub and a technician in one call is
      ordinary -- but the policy hides every *revoked* peer from it.
    * The **admin** connection sees revoked peers, which is what stops
      ``10.80.0.7`` being handed to a new technician the afternoon after the last
      one was revoked, leaving yesterday's firewall log naming the wrong person.
      But it is a separate transaction, so it cannot see our uncommitted rows.

    So the allocator asks both and unions the answers. The unique constraint on
    ``(tenant, network, assigned_ip)`` sees everything and would catch a mistake
    here, but it would catch it as an integrity error in the middle of enrolling
    somebody, which is not an error anybody can act on.
    """
    row = session.execute(
        text("SELECT address_range FROM tunnel_networks WHERE id = :id"),
        {"id": network_id},
    ).first()
    if row is None:
        raise UnknownNetwork(f"no tunnel network {network_id} in this tenant")

    taken = {
        str(taken_row.address)
        for taken_row in session.execute(
            text(
                "SELECT host(assigned_ip) AS address FROM tunnel_peers "
                "WHERE network_id = :id"
            ),
            {"id": network_id},
        ).all()
    }

    tenant_id = db_module.current_tenant(session.connection())
    if tenant_id is None:  # pragma: no cover - a tenant session always sets it
        raise TunnelError("no tenant context")
    with tenant_admin_session(tenant_id) as admin:
        taken |= {
            str(taken_row.address)
            for taken_row in admin.execute(
                text(
                    "SELECT host(assigned_ip) AS address FROM tunnel_peers "
                    "WHERE network_id = :id"
                ),
                {"id": network_id},
            ).all()
        }

    network = ipaddress.ip_network(str(row.address_range), strict=False)
    hosts = list(network.hosts())
    # The first address is the concentrator's own. Skipping it here rather than
    # relying on nobody asking is the difference between a tunnel that works and
    # one that fights its own gateway for an address.
    for candidate in hosts[1:]:
        if str(candidate) not in taken:
            return str(candidate)
    raise TunnelError(f"no free address left in {row.address_range}")


# ----------------------------------------------------------------------- peers


def enrol_hub_peer(
    session: Session,
    *,
    network_id: UUID,
    hub_id: UUID,
    public_key: str,
    label: Optional[str] = None,
    assigned_ip: Optional[str] = None,
    valid_until: Optional[datetime] = None,
    now: Optional[datetime] = None,
) -> PeerRecord:
    """Enrol a hub's own public key. Open-ended by default.

    A hub peer has no expiry because the hub is the fixed end of the tunnel: it
    is the house, and the house does not stop being the house on Friday. The
    revocable, time-limited credential is the *technician's*, which is the one a
    person carries around on a laptop.
    """
    _check_key(public_key)
    at = _aware(now or _utcnow())
    hub = session.execute(
        text("SELECT id, serial FROM hubs WHERE id = :id"), {"id": hub_id}
    ).first()
    if hub is None:
        raise TunnelError(f"no hub {hub_id} in this tenant")
    address = assigned_ip or _allocate_address(session, network_id)
    return _insert_peer(
        session,
        network_id=network_id,
        peer_kind="hub",
        hub_id=hub_id,
        user_id=None,
        label=label or f"hub {hub.serial}",
        public_key=public_key,
        assigned_ip=address,
        valid_from=at,
        valid_until=valid_until,
    )


def issue_technician_credential(
    session: Session,
    *,
    network_id: UUID,
    user_id: UUID,
    public_key: str,
    label: Optional[str] = None,
    valid_from: Optional[datetime] = None,
    valid_until: Optional[datetime] = None,
    assigned_ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> PeerRecord:
    """Enrol one technician's public key, for a bounded window.

    Three things are checked, and all three are checked by the database rather
    than by a branch here:

    * **The key is a public key.** Length and alphabet; see :func:`_check_key`.
    * **The person holds a live technician or installer grant.** The lookup goes
      through ``role_assignments``, whose SELECT policy already carries the time
      window -- so somebody whose employment grant lapsed last night cannot be
      given a tunnel credential this morning, and no code here had to remember to
      look at a date.
    * **The window closes.** ``valid_until`` is defaulted, bounded, and required
      by a CHECK constraint on the table. A technician credential that never
      expires is not something this schema can store.

    The private half of the keypair never comes near this service: the technician
    generates it on their own machine and sends the public half. There is nothing
    to return here that is secret, which is why this function returns a record
    rather than a credential.
    """
    _check_key(public_key)
    at = _aware(now or _utcnow())
    opens = _aware(valid_from) if valid_from is not None else at
    closes = _aware(valid_until) if valid_until is not None else opens + DEFAULT_TECHNICIAN_WINDOW
    if closes <= opens:
        raise TunnelError("a credential's window must close after it opens")
    if closes - opens > MAX_TECHNICIAN_WINDOW:
        raise TunnelError(
            f"a technician credential may not run longer than "
            f"{MAX_TECHNICIAN_WINDOW.days} days; asked for {(closes - opens).days}"
        )

    person = session.execute(
        text(
            """
            SELECT u.id, u.display_name
              FROM users u
              JOIN role_assignments ra ON ra.user_id = u.id
             WHERE u.id = :user_id
               AND u.is_active
               AND ra.role::text = ANY(CAST(:roles AS text[]))
             LIMIT 1
            """
        ),
        {"user_id": user_id, "roles": list(TUNNEL_ROLES)},
    ).first()
    if person is None:
        raise TunnelError(
            f"user {user_id} does not hold a live technician or installer grant in "
            "this tenant; a tunnel credential follows the role, not the other way "
            "round"
        )

    address = assigned_ip or _allocate_address(session, network_id)
    record = _insert_peer(
        session,
        network_id=network_id,
        peer_kind="technician",
        hub_id=None,
        user_id=user_id,
        label=label or f"technician {person.display_name}",
        public_key=public_key,
        assigned_ip=address,
        valid_from=opens,
        valid_until=closes,
    )
    _LOG.info(
        "issued a tunnel credential to %s until %s",
        person.display_name,
        closes.isoformat(timespec="seconds"),
    )
    return record


def _insert_peer(
    session: Session,
    *,
    network_id: UUID,
    peer_kind: str,
    hub_id: Optional[UUID],
    user_id: Optional[UUID],
    label: str,
    public_key: str,
    assigned_ip: str,
    valid_from: datetime,
    valid_until: Optional[datetime],
) -> PeerRecord:
    # The id is generated here rather than by the database, and that is
    # load-bearing rather than a style choice -- it is the same subtlety
    # ``cloud/api/tenants.py`` documents when it issues a role assignment.
    # PostgreSQL applies the SELECT policies to the rows an INSERT *returns*, and
    # ``tunnel_peers_effective`` hides a credential whose window is not open. A
    # credential pre-issued for next Tuesday is therefore not selectable yet, so
    # a ``RETURNING id`` would make a perfectly legal insert fail with "new row
    # violates row-level security policy" -- the wrong error, about the wrong
    # thing, on a path the schema deliberately permits. A plain INSERT is checked
    # only against ``tunnel_peers_enrol``.
    peer_id = uuid4()
    session.execute(
        text(
            """
            INSERT INTO tunnel_peers
                (id, tenant_id, network_id, peer_kind, hub_id, user_id, label,
                 public_key, assigned_ip, valid_from, valid_until, created_at)
            VALUES
                (:id, veyviz_current_tenant(), :network_id, :peer_kind, :hub_id,
                 :user_id, :label, :public_key, CAST(:assigned_ip AS inet),
                 :valid_from, :valid_until, now())
            """
        ),
        {
            "id": peer_id,
            "network_id": network_id,
            "peer_kind": peer_kind,
            "hub_id": hub_id,
            "user_id": user_id,
            "label": label,
            "public_key": public_key,
            "assigned_ip": assigned_ip,
            "valid_from": valid_from,
            "valid_until": valid_until,
        },
    )
    _bump_serial(session, network_id)
    return PeerRecord(
        id=peer_id,
        network_id=network_id,
        peer_kind=peer_kind,
        label=label,
        public_key=public_key,
        assigned_ip=assigned_ip,
        valid_from=valid_from,
        valid_until=valid_until,
        hub_id=hub_id,
        user_id=user_id,
    )


def revoke_peer(
    session: Session,
    peer_id: UUID,
    *,
    reason: str,
    revoked_by: Optional[UUID] = None,
    now: Optional[datetime] = None,
) -> bool:
    """Cut a credential off. **Effective at the instant this returns.**

    Returns False when there was nothing to revoke -- an unknown peer, or one
    already revoked, or one belonging to another integrator. All three look the
    same from here and that is deliberate.

    The read and the authorisation happen on the app connection, so the tenant
    and the window are applied by the policy that hides a closed credential; the
    write happens on ``veyviz_admin_app``, because PostgreSQL checks an updated
    row against the SELECT policies too and a role that cannot see a revoked peer
    cannot produce one. The serial bump goes in the same admin transaction, so
    there is no state in which the credential is dead and the concentrator has
    not been told.

    No configuration is regenerated here, and none needs to be: the peer stops
    being visible to :func:`authorized_peers` and :func:`authorize_peer` in the
    same instant, so the *next* read of either -- by anybody, for any reason --
    already excludes it. That is the whole of "immediately, not at the next
    renewal".
    """
    at = _aware(now or _utcnow())
    peer = session.execute(
        text("SELECT id, network_id, label FROM tunnel_peers WHERE id = :id"),
        {"id": peer_id},
    ).first()
    if peer is None:
        return False

    tenant_id = db_module.current_tenant(session.connection())
    if tenant_id is None:  # pragma: no cover - a tenant session always sets it
        raise TunnelError("no tenant context")

    # Any session this credential still has open is closed with it: a row saying
    # a technician was connected for ever, after their key stopped working, is an
    # audit trail that lies.
    #
    # Done on the *app* connection, unlike the revocation itself, and the reason
    # is the one that bit the address allocator: the admin session is a separate
    # transaction, so it cannot see a session row this transaction opened and has
    # not committed. ``tunnel_sessions`` carries the ordinary tenant policy with
    # no window in it, so the app role may write it. The trade-off is stated
    # rather than hidden: if the caller's transaction later rolls back, the
    # revocation stands and the session row stays open. That is the safe
    # direction -- the credential is the security boundary and the session row is
    # the paperwork.
    session.execute(
        text(
            "UPDATE tunnel_sessions SET closed_at = :at "
            "WHERE peer_id = :id AND closed_at IS NULL"
        ),
        {"at": at, "id": peer_id},
    )

    with tenant_admin_session(tenant_id) as admin:
        result = admin.execute(
            text(
                "UPDATE tunnel_peers SET revoked_at = :at, revoked_by = :by, "
                "revocation_reason = :reason WHERE id = :id AND revoked_at IS NULL"
            ),
            {"at": at, "by": revoked_by, "reason": reason, "id": peer_id},
        )
        if result.rowcount == 0:  # pragma: no cover - raced with another revoke
            return False
        admin.execute(
            text(
                "UPDATE tunnel_networks SET config_serial = config_serial + 1, "
                "updated_at = :at WHERE id = :id"
            ),
            {"at": at, "id": peer.network_id},
        )
    _LOG.warning("revoked tunnel credential %s (%s): %s", peer_id, peer.label, reason)
    return True


# ------------------------------------------------------------- authorisation


def _peer(row: Any) -> PeerRecord:
    return PeerRecord(
        id=row.id,
        network_id=row.network_id,
        peer_kind=str(row.peer_kind),
        label=str(row.label),
        public_key=str(row.public_key),
        assigned_ip=str(row.assigned_ip),
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        hub_id=row.hub_id,
        user_id=row.user_id,
        last_handshake_at=row.last_handshake_at,
    )


_PEER_COLUMNS: Final[str] = (
    "id, network_id, peer_kind, hub_id, user_id, label, public_key, "
    "host(assigned_ip) AS assigned_ip, valid_from, valid_until, last_handshake_at"
)


def authorize_peer(
    session: Session, *, network_id: UUID, public_key: str
) -> AuthorizationResult:
    """May this key carry traffic on this network right now?

    The whole decision is a SELECT with no date predicate in it. Everything that
    makes the answer "no" -- never enrolled, not yet open, expired, revoked --
    is applied by the policy in ``080_fleet_backup_billing_tunnels.sql``, which
    is why revocation needs nothing to run and nothing to expire.
    """
    row = session.execute(
        text(
            f"SELECT {_PEER_COLUMNS} FROM tunnel_peers "
            "WHERE network_id = :network_id AND public_key = :public_key"
        ),
        {"network_id": network_id, "public_key": public_key},
    ).first()
    if row is None:
        return AuthorizationResult(
            allowed=False,
            reason=(
                "no live peer with that key on this network. It was never "
                "enrolled, its window has not opened, its window has closed, or "
                "it was revoked -- the database does not distinguish, and neither "
                "does this answer."
            ),
        )
    return AuthorizationResult(allowed=True, reason="enrolled and in force", peer=_peer(row))


def authorized_peers(session: Session, network_id: UUID) -> List[PeerRecord]:
    """Every peer allowed on this network at this instant.

    No ``WHERE revoked_at IS NULL``, no ``AND valid_until > now()``. Delete every
    predicate this function has and its result does not change, because the only
    predicate that matters is the policy.
    """
    rows = session.execute(
        text(
            f"SELECT {_PEER_COLUMNS} FROM tunnel_peers WHERE network_id = :id "
            "ORDER BY peer_kind, label"
        ),
        {"id": network_id},
    ).all()
    return [_peer(row) for row in rows]


def render_wireguard_config(session: Session, network_id: UUID) -> str:
    """The concentrator's ``[Peer]`` blocks, as it would write them to disk.

    Generated on every read from the live allow-list rather than kept as a file
    that something has to remember to rewrite. A revoked technician is absent
    from the very next render -- there is no stale copy anywhere, because there is
    no copy.
    """
    network = session.execute(
        text(
            "SELECT id, name, address_range, endpoint_port, config_serial "
            "FROM tunnel_networks WHERE id = :id"
        ),
        {"id": network_id},
    ).first()
    if network is None:
        raise UnknownNetwork(f"no tunnel network {network_id} in this tenant")

    lines = [
        f"# veyviz tunnel {network.name} (serial {network.config_serial})",
        "# generated from the live registry; do not edit",
        "[Interface]",
        f"ListenPort = {network.endpoint_port}",
        "# PrivateKey is read from the concentrator's own key file and is not",
        "# stored in, or served by, this service.",
        "",
    ]
    for peer in authorized_peers(session, network_id):
        lines.append(f"# {peer.peer_kind}: {peer.label}")
        if peer.valid_until is not None:
            lines.append(f"# valid until {peer.valid_until.isoformat(timespec='seconds')}")
        lines.append("[Peer]")
        lines.append(f"PublicKey = {peer.public_key}")
        lines.append(f"AllowedIPs = {peer.assigned_ip}/32")
        lines.append("")
    return "\n".join(lines)


def list_peers(
    session: Session, *, network_id: Optional[UUID] = None
) -> List[PeerRecord]:
    """Live peers, tenant-wide or on one network. Revoked ones are not rows here."""
    rows = session.execute(
        text(
            f"SELECT {_PEER_COLUMNS} FROM tunnel_peers "
            "WHERE (CAST(:network_id AS uuid) IS NULL "
            "       OR network_id = CAST(:network_id AS uuid)) "
            "ORDER BY peer_kind, label"
        ),
        {"network_id": network_id},
    ).all()
    return [_peer(row) for row in rows]


# -------------------------------------------------------------------- sessions


def open_support_session(
    session: Session,
    *,
    peer_id: UUID,
    hub_id: UUID,
    reason: str,
    ticket_ref: Optional[str] = None,
    now: Optional[datetime] = None,
) -> UUID:
    """Record that a technician is on the tunnel to a house, and why.

    The peer lookup goes through the same policy as everything else, so a revoked
    credential cannot open a session -- not because this function checks a date,
    but because there is no visible peer row to name. The foreign key is *not*
    the thing that stops it: PostgreSQL runs referential integrity checks with
    row security off, so the constraint would happily accept a revoked peer. The
    lookup above is the enforcement, and it enforces by reading the policy.

    A reason is required. "Somebody was in your house's network at 02:40" is a
    sentence a customer is entitled to have an answer to, and an optional field
    is one that is empty on precisely the rows anybody ever asks about.
    """
    if not reason or not reason.strip():
        raise TunnelError("a support session needs a reason; it is what a customer reads")
    at = _aware(now or _utcnow())
    peer = session.execute(
        text("SELECT id, peer_kind, user_id FROM tunnel_peers WHERE id = :id"),
        {"id": peer_id},
    ).first()
    if peer is None:
        raise UnknownPeer(
            f"no live tunnel credential {peer_id}; it was never enrolled, has "
            "expired, or was revoked"
        )
    row = session.execute(
        text(
            """
            INSERT INTO tunnel_sessions
                (tenant_id, peer_id, hub_id, user_id, opened_at, reason,
                 ticket_ref, created_at)
            VALUES
                (veyviz_current_tenant(), :peer_id, :hub_id, :user_id, :at,
                 :reason, :ticket_ref, :at)
            RETURNING id
            """
        ),
        {
            "peer_id": peer_id,
            "hub_id": hub_id,
            "user_id": peer.user_id,
            "at": at,
            "reason": reason.strip(),
            "ticket_ref": ticket_ref,
        },
    ).one()
    _LOG.info("tunnel session %s opened to hub %s: %s", row.id, hub_id, reason)
    return row.id


def close_session(
    session: Session, session_id: UUID, *, now: Optional[datetime] = None
) -> bool:
    """Close a support session. False when it was already closed."""
    result = session.execute(
        text(
            "UPDATE tunnel_sessions SET closed_at = :at WHERE id = :id "
            "AND closed_at IS NULL"
        ),
        {"at": _aware(now or _utcnow()), "id": session_id},
    )
    return result.rowcount > 0


def list_sessions(
    session: Session, *, hub_id: Optional[UUID] = None, limit: int = 100
) -> List[Dict[str, Any]]:
    """Who was on the tunnel, to which house, when, and why.

    Reads ``tunnel_sessions`` and joins the peer *optionally*: the session row
    outlives the credential's window, and a revoked peer is invisible to this
    connection, so an inner join would hide exactly the sessions somebody is
    asking about.
    """
    rows = session.execute(
        text(
            """
            SELECT s.id, s.peer_id, s.hub_id, h.serial AS hub_serial, s.user_id,
                   u.display_name AS technician, s.opened_at, s.closed_at,
                   s.reason, s.ticket_ref
              FROM tunnel_sessions s
              JOIN hubs h ON h.id = s.hub_id
              LEFT JOIN users u ON u.id = s.user_id
             WHERE (CAST(:hub_id AS uuid) IS NULL OR s.hub_id = CAST(:hub_id AS uuid))
             ORDER BY s.opened_at DESC
             LIMIT :limit
            """
        ),
        {"hub_id": hub_id, "limit": max(1, min(limit, 500))},
    ).all()
    return [dict(row._mapping) for row in rows]


# --------------------------------------------------------------------- the API
#
# Read, enrol, revoke and record. There is deliberately no endpoint here that
# does anything *through* a tunnel: this module decides who may connect, and the
# connecting is between a technician's WireGuard client and a concentrator that
# never asks this service what to switch.


class NetworkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    endpoint_host: str
    public_key: str
    address_range: str
    endpoint_port: int = 51820


class NetworkOut(BaseModel):
    id: UUID
    name: str
    endpoint_host: str
    endpoint_port: int
    public_key: str
    address_range: str
    config_serial: int
    is_active: bool


class HubPeerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network_id: UUID
    hub_id: UUID
    public_key: str
    label: Optional[str] = None


class TechnicianPeerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network_id: UUID
    user_id: UUID
    public_key: str
    label: Optional[str] = None
    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None


class PeerOut(BaseModel):
    """An enrolled peer. **No private key field, here or in the table.**"""

    id: UUID
    network_id: UUID
    peer_kind: str
    label: str
    public_key: str
    assigned_ip: str
    valid_from: datetime
    valid_until: Optional[datetime] = None
    hub_id: Optional[UUID] = None
    user_id: Optional[UUID] = None
    last_handshake_at: Optional[datetime] = None


class RevokeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str


class RevokeOut(BaseModel):
    revoked: bool
    effective_at: datetime
    live_peers: int


class SessionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    peer_id: UUID
    hub_id: UUID
    reason: str
    ticket_ref: Optional[str] = None


class SessionOut(BaseModel):
    id: UUID
    peer_id: UUID
    hub_id: UUID
    hub_serial: str
    user_id: Optional[UUID] = None
    technician: Optional[str] = None
    opened_at: datetime
    closed_at: Optional[datetime] = None
    reason: str
    ticket_ref: Optional[str] = None


router = APIRouter(prefix="/v1/tunnels", tags=["tunnels"])


def _peer_out(record: PeerRecord) -> PeerOut:
    return PeerOut(**vars(record))


@router.get("/networks", response_model=List[NetworkOut])
def read_networks(
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[NetworkOut]:
    return [NetworkOut(**row) for row in list_networks(session)]


@router.post("/networks", response_model=NetworkOut, status_code=status.HTTP_201_CREATED)
def create_network_route(
    body: NetworkIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> NetworkOut:
    try:
        network_id = create_network(
            session,
            name=body.name,
            endpoint_host=body.endpoint_host,
            public_key=body.public_key,
            address_range=body.address_range,
            endpoint_port=body.endpoint_port,
        )
    except TunnelError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    row = next(item for item in list_networks(session) if item["id"] == network_id)
    return NetworkOut(**row)


@router.get("/peers", response_model=List[PeerOut])
def read_peers(
    network_id: Optional[UUID] = None,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[PeerOut]:
    """Live peers. A revoked credential is not in this list -- it is not a row."""
    return [_peer_out(peer) for peer in list_peers(session, network_id=network_id)]


@router.post("/peers/hub", response_model=PeerOut, status_code=status.HTTP_201_CREATED)
def enrol_hub(
    body: HubPeerIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> PeerOut:
    try:
        return _peer_out(
            enrol_hub_peer(
                session,
                network_id=body.network_id,
                hub_id=body.hub_id,
                public_key=body.public_key,
                label=body.label,
            )
        )
    except UnknownNetwork as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TunnelError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/peers/technician", response_model=PeerOut, status_code=status.HTTP_201_CREATED
)
def enrol_technician(
    body: TechnicianPeerIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> PeerOut:
    """Issue one technician one time-limited credential.

    Nothing secret comes back: the technician generated their keypair on their
    own machine and sent the public half, so there is no private key for this
    response to leak and none for this service to store.
    """
    try:
        return _peer_out(
            issue_technician_credential(
                session,
                network_id=body.network_id,
                user_id=body.user_id,
                public_key=body.public_key,
                label=body.label,
                valid_from=body.valid_from,
                valid_until=body.valid_until,
            )
        )
    except UnknownNetwork as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TunnelError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/peers/{peer_id}/revoke", response_model=RevokeOut)
def revoke(
    peer_id: UUID,
    body: RevokeIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> RevokeOut:
    """Cut a credential off. Effective before this response is written.

    ``live_peers`` is read back *after* the revocation, from the same allow-list
    the concentrator reads, so the response itself is evidence that the peer is
    already gone rather than scheduled to go.
    """
    at = _utcnow()
    network_id = session.execute(
        text("SELECT network_id FROM tunnel_peers WHERE id = :id"), {"id": peer_id}
    ).scalar()
    revoked = revoke_peer(
        session, peer_id, reason=body.reason, revoked_by=principal.user_id, now=at
    )
    if not revoked:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no live credential with that id",
        )
    live = len(list_peers(session, network_id=network_id))
    return RevokeOut(revoked=True, effective_at=at, live_peers=live)


@router.get("/networks/{network_id}/wg-config")
def read_wireguard_config(
    network_id: UUID,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> Response:
    """The concentrator's peer configuration, rendered from the live registry.

    Served to the integrator's own infrastructure. It contains public keys and
    addresses; the concentrator's private key lives on the concentrator and is
    read from its own file, which is why the rendered ``[Interface]`` block says
    so instead of carrying one.
    """
    try:
        body = render_wireguard_config(session, network_id)
    except UnknownNetwork as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return Response(content=body, media_type="text/plain; charset=utf-8")


@router.get("/sessions", response_model=List[SessionOut])
def read_sessions(
    hub_id: Optional[UUID] = None,
    limit: int = 100,
    principal: Principal = Depends(requires(Capability.READ_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[SessionOut]:
    """Who has been in this house's network, and why. Readable by the customer.

    ``READ_TENANT`` rather than ``MANAGE_TENANT``, unlike everything else here:
    the point of recording a support session is that the people who live in the
    house can see it happened.
    """
    return [SessionOut(**row) for row in list_sessions(session, hub_id=hub_id, limit=limit)]


@router.post("/sessions", response_model=SessionOut, status_code=status.HTTP_201_CREATED)
def open_session_route(
    body: SessionIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> SessionOut:
    try:
        session_id = open_support_session(
            session,
            peer_id=body.peer_id,
            hub_id=body.hub_id,
            reason=body.reason,
            ticket_ref=body.ticket_ref,
        )
    except UnknownPeer as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TunnelError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    row = next(
        item for item in list_sessions(session, limit=500) if item["id"] == session_id
    )
    return SessionOut(**row)


@router.post("/sessions/{session_id}/close", response_model=SessionOut)
def close_session_route(
    session_id: UUID,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> SessionOut:
    close_session(session, session_id)
    for item in list_sessions(session, limit=500):
        if item["id"] == session_id:
            return SessionOut(**item)
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="no such tunnel session"
    )
