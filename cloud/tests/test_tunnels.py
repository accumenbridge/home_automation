"""The tunnel registry, and the one property it exists to guarantee.

**Revoking a technician's credential takes effect immediately, not at the next
renewal.** ``test_revoking_a_technician_takes_effect_immediately`` is the test
this file is for, and it is written to fail if the mechanism is ever moved into
application code: it revokes and then re-asks, in the same transaction, with
nothing scheduled and nothing swept, and requires the answer to have already
changed.

The rest guard the ways a revocation is *nearly* immediate, which is the same as
not immediate at all:

* the decision changes but the generated concentrator configuration does not
  (``test_the_rendered_configuration_drops_a_revoked_peer_on_the_next_read``);
* the credential is dead but a session opened with it stays open
  (``test_revoking_closes_the_session_that_was_open``);
* the row can be un-revoked by pushing its expiry forward
  (``test_a_revoked_credential_cannot_be_resurrected_by_an_update``);
* the address is recycled the same afternoon, so yesterday's firewall log now
  names somebody else
  (``test_a_revoked_peers_address_is_not_handed_to_the_next_technician``).

And two about what is stored: this registry holds public keys and grants, and
``test_the_tunnel_registry_holds_no_private_keys`` enumerates the columns so a
later one cannot be added quietly.
"""

from __future__ import annotations

import base64
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from cloud import db as db_module
from cloud.api import auth as auth_module
from cloud.api import tunnels as tunnels_module
from cloud.api.auth import AuthSettings, configure_auth, issue_token
from cloud.api.tunnels import (
    MAX_TECHNICIAN_WINDOW,
    TunnelError,
    UnknownPeer,
    authorize_peer,
    authorized_peers,
    close_session,
    create_network,
    enrol_hub_peer,
    issue_technician_credential,
    list_peers,
    list_sessions,
    open_support_session,
    render_wireguard_config,
    revoke_peer,
)
from cloud.models import Role, RoleAssignment, ScopeType, User
from cloud.tests.conftest import SeededTenant, TwoTenants  # noqa: F401  (typing)

#: Anchored to the real clock, and deliberately so. Unlike ``sim/`` and
#: ``hub/``, the cloud *is* the real world's clock: a credential's window is
#: compared against ``now()`` inside a PostgreSQL policy, so a test that pinned
#: T0 to a date in the past would be testing credentials that had already
#: expired before the first assertion. Same reasoning as ``make_guest`` in
#: conftest, which expresses guest windows relative to now for the same reason.
T0 = datetime.now(timezone.utc)

TUNNEL_TABLES: Tuple[str, ...] = ("tunnel_networks", "tunnel_peers", "tunnel_sessions")

#: Every column the registry is permitted to have. Enumerated for the same
#: reason ``tenant_branding``'s columns are: this is the table whose contents
#: decide who can reach into somebody's house, and a column added here without
#: anybody noticing is the whole product's security story quietly changing.
ALLOWED_PEER_COLUMNS = {
    "id",
    "tenant_id",
    "network_id",
    "peer_kind",
    "hub_id",
    "user_id",
    "label",
    "public_key",
    "assigned_ip",
    "valid_from",
    "valid_until",
    "revoked_at",
    "revoked_by",
    "revocation_reason",
    "last_handshake_at",
    "created_at",
}

ALLOWED_NETWORK_COLUMNS = {
    "id",
    "tenant_id",
    "name",
    "endpoint_host",
    "endpoint_port",
    "public_key",
    "address_range",
    "config_serial",
    "is_active",
    "created_at",
    "updated_at",
}


def wg_key() -> str:
    """A well-formed WireGuard public key: 32 bytes, base64, 44 characters."""
    return base64.b64encode(os.urandom(32)).decode("ascii")


# ------------------------------------------------------------------ fixtures


@pytest.fixture()
def auth_settings() -> Iterator[AuthSettings]:
    previous = auth_module.current_auth_settings()
    settings = configure_auth(
        AuthSettings(secret=uuid.uuid4().bytes * 2, token_ttl_s=3600, pbkdf2_iterations=1000)
    )
    try:
        yield settings
    finally:
        configure_auth(previous)


@pytest.fixture()
def api(auth_settings: AuthSettings) -> FastAPI:
    application = FastAPI(title="veyviz-cloud-tunnels")
    application.include_router(auth_module.router)
    application.include_router(tunnels_module.router)
    return application


@pytest.fixture()
def client(api: FastAPI) -> Iterator[TestClient]:
    with TestClient(api) as test_client:
        yield test_client


@pytest.fixture()
def make_person() -> Callable[..., uuid.UUID]:
    """``make_person(tenant, role=Role.TECHNICIAN)`` -> user id, with a grant."""

    def _make(
        tenant: "SeededTenant",
        *,
        role: Role = Role.TECHNICIAN,
        valid_from: Optional[datetime] = None,
        valid_until: Optional[datetime] = None,
        display_name: str = "Field Technician",
    ) -> uuid.UUID:
        with db_module.platform_session() as session:
            user = User(
                tenant_id=tenant.tenant_id,
                email=f"{role.value}-{uuid.uuid4().hex[:6]}@{tenant.slug}.example",
                display_name=display_name,
            )
            session.add(user)
            session.flush()
            session.add(
                RoleAssignment(
                    tenant_id=tenant.tenant_id,
                    user_id=user.id,
                    role=role,
                    scope_type=ScopeType.TENANT,
                    valid_from=valid_from or datetime.now(timezone.utc) - timedelta(days=1),
                    valid_until=valid_until,
                )
            )
            session.flush()
            return user.id

    return _make


@pytest.fixture()
def token_for(auth_settings: AuthSettings, make_person: Callable[..., uuid.UUID]) -> Callable[..., str]:
    def _token(tenant: "SeededTenant", *, role: Role = Role.TENANT_ADMIN) -> str:
        user_id = make_person(tenant, role=role, display_name=f"{tenant.name} {role.value}")
        return issue_token(
            tenant_id=tenant.tenant_id,
            user_id=user_id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )

    return _token


@pytest.fixture()
def a_network(tenants: "TwoTenants") -> Callable[..., uuid.UUID]:
    """A concentrator per tenant, on its own address range."""

    def _make(tenant: "SeededTenant", *, cidr: str = "10.80.0.0/24") -> uuid.UUID:
        with db_module.tenant_session(tenant.tenant_id) as session:
            return create_network(
                session,
                name=f"{tenant.slug}-support",
                endpoint_host=f"tunnel.{tenant.slug}.example",
                public_key=wg_key(),
                address_range=cidr,
                now=T0,
            )

    return _make


@pytest.fixture()
def a_technician(
    a_network: Callable[..., uuid.UUID], make_person: Callable[..., uuid.UUID]
) -> Callable[..., Dict[str, Any]]:
    """One concentrator, one enrolled hub, one technician with a live credential."""

    def _build(
        tenant: "SeededTenant",
        *,
        valid_until: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        network_id = a_network(tenant)
        user_id = make_person(tenant)
        hub_key = wg_key()
        tech_key = wg_key()
        with db_module.tenant_session(tenant.tenant_id) as session:
            hub_peer = enrol_hub_peer(
                session,
                network_id=network_id,
                hub_id=tenant.hub_id,
                public_key=hub_key,
                now=T0,
            )
            peer = issue_technician_credential(
                session,
                network_id=network_id,
                user_id=user_id,
                public_key=tech_key,
                valid_from=T0,
                valid_until=valid_until or T0 + timedelta(hours=8),
                now=T0,
            )
        return {
            "tenant": tenant,
            "network_id": network_id,
            "user_id": user_id,
            "hub_peer": hub_peer,
            "peer": peer,
            "hub_key": hub_key,
            "tech_key": tech_key,
        }

    return _build


# ============================================ THE TEST THIS FILE EXISTS FOR


def test_revoking_a_technician_takes_effect_immediately(
    tenants: "TwoTenants",
    a_technician: Callable[..., Dict[str, Any]],
    platform_engine: Engine,
) -> None:
    """Revoke, then ask again in the same transaction. The answer has changed.

    Nothing is swept, nothing is scheduled, no configuration is regenerated and
    no cache is invalidated -- because there is no cache and no schedule. The
    revoked row is not visible to ``veyviz_app`` the instant ``revoked_at`` is
    written, so every reader of the registry is already looking at a world
    without that credential.

    The three readers are checked separately, because "the API says no while the
    concentrator's file still says yes" is a revocation that has not happened:
    the authorisation answer, the allow-list, and the rendered configuration.
    """
    alpha = tenants.alpha
    built = a_technician(alpha)
    network_id, tech_key = built["network_id"], built["tech_key"]

    with db_module.tenant_session(alpha.tenant_id) as session:
        # Before: allowed, listed, and in the file.
        assert authorize_peer(session, network_id=network_id, public_key=tech_key).allowed
        assert tech_key in {peer.public_key for peer in authorized_peers(session, network_id)}
        assert tech_key in render_wireguard_config(session, network_id)

        assert revoke_peer(
            session,
            built["peer"].id,
            reason="the laptop was stolen at the airport",
            now=T0 + timedelta(hours=1),
        )

        # After -- same session, same transaction, next statement.
        decision = authorize_peer(session, network_id=network_id, public_key=tech_key)
        assert decision.allowed is False
        assert decision.peer is None
        assert tech_key not in {
            peer.public_key for peer in authorized_peers(session, network_id)
        }
        assert tech_key not in render_wireguard_config(session, network_id)

        # And the hub's own peer is untouched: this is a revocation, not an outage.
        assert built["hub_key"] in render_wireguard_config(session, network_id)
        assert authorize_peer(
            session, network_id=network_id, public_key=built["hub_key"]
        ).allowed

    # The row survives, because it is the evidence that somebody had access
    # between two instants. Read as a superuser, which is the only connection
    # that can see it at all.
    with platform_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT revoked_at, revocation_reason FROM tunnel_peers "
                "WHERE public_key = :key"
            ),
            {"key": tech_key},
        ).one()
    assert row.revoked_at == T0 + timedelta(hours=1)
    assert row.revocation_reason == "the laptop was stolen at the airport"

    # Revoking twice is not an error and not a second event.
    with db_module.tenant_session(alpha.tenant_id) as session:
        assert revoke_peer(session, built["peer"].id, reason="again") is False


def test_the_rendered_configuration_drops_a_revoked_peer_on_the_next_read(
    tenants: "TwoTenants", a_technician: Callable[..., Dict[str, Any]]
) -> None:
    """There is no stale copy of the allow-list, because there is no copy.

    A registry that wrote a config file and pushed it would be exactly as fast as
    whatever pushes it, which is the "next renewal" this requirement rules out.
    Rendering from the live rows on every read means the file cannot lag the
    decision -- and the concentrator's serial moves, so it knows to re-read.
    """
    alpha = tenants.alpha
    built = a_technician(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        before_serial = session.execute(
            text("SELECT config_serial FROM tunnel_networks WHERE id = :id"),
            {"id": built["network_id"]},
        ).scalar_one()
        config = render_wireguard_config(session, built["network_id"])
        assert config.count("[Peer]") == 2

        revoke_peer(session, built["peer"].id, reason="job finished", now=T0)

        after = render_wireguard_config(session, built["network_id"])
        after_serial = session.execute(
            text("SELECT config_serial FROM tunnel_networks WHERE id = :id"),
            {"id": built["network_id"]},
        ).scalar_one()
    assert after.count("[Peer]") == 1
    assert built["tech_key"] not in after
    assert after_serial > before_serial

    # And the file it renders never contains a private key, only public ones.
    assert "PrivateKey =" not in after
    assert "PublicKey =" in after


def test_revoking_closes_the_session_that_was_open(
    tenants: "TwoTenants",
    a_technician: Callable[..., Dict[str, Any]],
    platform_engine: Engine,
) -> None:
    """An audit trail that says somebody is still connected after their key died lies.

    The session row is the answer to "who was in my house's network, and when",
    and leaving it open for ever would make every such answer suspect.
    """
    alpha = tenants.alpha
    built = a_technician(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        session_id = open_support_session(
            session,
            peer_id=built["peer"].id,
            hub_id=alpha.hub_id,
            reason="customer reports the pump schedule is not running",
            ticket_ref="VEY-4412",
            now=T0,
        )
        revoke_peer(
            session, built["peer"].id, reason="shift ended", now=T0 + timedelta(hours=2)
        )
        rows = list_sessions(session, hub_id=alpha.hub_id)

    assert len(rows) == 1
    assert rows[0]["id"] == session_id
    assert rows[0]["closed_at"] == T0 + timedelta(hours=2)
    assert rows[0]["reason"] == "customer reports the pump schedule is not running"
    assert rows[0]["ticket_ref"] == "VEY-4412"
    # Still readable after the credential is gone: the LEFT JOIN in list_sessions
    # is what makes that true, since the peer row itself is now invisible.
    assert rows[0]["technician"] == "Field Technician"


def test_a_revoked_credential_cannot_open_a_support_session(
    tenants: "TwoTenants", a_technician: Callable[..., Dict[str, Any]]
) -> None:
    """"Revoked" and "never existed" are the same answer, by the same mechanism."""
    alpha = tenants.alpha
    built = a_technician(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        revoke_peer(session, built["peer"].id, reason="revoked", now=T0)
        with pytest.raises(UnknownPeer):
            open_support_session(
                session,
                peer_id=built["peer"].id,
                hub_id=alpha.hub_id,
                reason="one more look",
                now=T0 + timedelta(minutes=1),
            )
        with pytest.raises(UnknownPeer):
            open_support_session(
                session,
                peer_id=uuid.uuid4(),
                hub_id=alpha.hub_id,
                reason="invented",
                now=T0,
            )


def test_revocation_over_http_reports_the_state_after_it_happened(
    tenants: "TwoTenants",
    a_technician: Callable[..., Dict[str, Any]],
    token_for: Callable[..., str],
    client: TestClient,
) -> None:
    """The response body is evidence rather than a promise.

    ``live_peers`` is read back from the same allow-list the concentrator reads,
    *after* the revocation, so a body that said "revoked: true" while the peer
    was still live could not be produced.
    """
    alpha = tenants.alpha
    built = a_technician(alpha)
    headers = {"Authorization": f"Bearer {token_for(alpha)}"}

    listed = client.get("/v1/tunnels/peers", headers=headers)
    assert listed.status_code == 200
    assert len(listed.json()) == 2

    revoked = client.post(
        f"/v1/tunnels/peers/{built['peer'].id}/revoke",
        json={"reason": "contract ended"},
        headers=headers,
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] is True
    assert revoked.json()["live_peers"] == 1

    assert len(client.get("/v1/tunnels/peers", headers=headers).json()) == 1
    # A second revocation of the same credential is a 404: there is no live
    # credential with that id any more, which is exactly the truth.
    assert (
        client.post(
            f"/v1/tunnels/peers/{built['peer'].id}/revoke",
            json={"reason": "again"},
            headers=headers,
        ).status_code
        == 404
    )

    config = client.get(
        f"/v1/tunnels/networks/{built['network_id']}/wg-config", headers=headers
    )
    assert config.status_code == 200
    assert built["tech_key"] not in config.text
    assert built["hub_key"] in config.text


# ====================================== the window, at the database, not in code


def test_an_expired_credential_is_denied_by_the_database(
    tenants: "TwoTenants",
    a_network: Callable[..., uuid.UUID],
    make_person: Callable[..., uuid.UUID],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """Three credentials, one query, one connection. Only the live one is a row.

    The same shape as ``test_expired_guest_is_denied_by_the_database``, and
    deliberately so: expiry and revocation are the same mechanism as tenancy
    isolation, so there is one thing to get right rather than three. Run through
    bare psycopg as ``veyviz_app`` -- no model, no session, no query builder --
    so no application-layer filter can be what makes it pass.
    """
    alpha = tenants.alpha
    network_id = a_network(alpha)
    user_id = make_person(alpha)
    live, expired, not_yet, revoked = (wg_key() for _ in range(4))
    now = datetime.now(timezone.utc)

    def plant(key: str, opens: timedelta, closes: timedelta, address: str, gone: bool) -> uuid.UUID:
        with db_module.platform_session() as session:
            return session.execute(
                text(
                    "INSERT INTO tunnel_peers (tenant_id, network_id, peer_kind, "
                    "user_id, label, public_key, assigned_ip, valid_from, "
                    "valid_until, revoked_at) VALUES (:t, :n, 'technician', :u, "
                    ":label, :key, CAST(:ip AS inet), :from, :until, :revoked) "
                    "RETURNING id"
                ),
                {
                    "t": alpha.tenant_id,
                    "n": network_id,
                    "u": user_id,
                    "label": address,
                    "key": key,
                    "ip": address,
                    "from": now + opens,
                    "until": now + closes,
                    "revoked": now if gone else None,
                },
            ).scalar_one()

    ids = {
        "live": plant(live, timedelta(hours=-1), timedelta(hours=1), "10.80.0.101", False),
        "expired": plant(expired, timedelta(hours=-2), timedelta(minutes=-1), "10.80.0.102", False),
        "not_yet": plant(not_yet, timedelta(hours=1), timedelta(hours=2), "10.80.0.103", False),
        "revoked": plant(revoked, timedelta(hours=-1), timedelta(hours=1), "10.80.0.104", True),
    }

    # All four rows exist. Nothing has been deleted by anything.
    with platform_engine.connect() as connection:
        assert (
            connection.execute(text("SELECT count(*) FROM tunnel_peers")).scalar_one() == 4
        )

    lookup = "SELECT id FROM tunnel_peers WHERE id = %s"
    assert raw_app_sql(lookup, (ids["live"],), tenant=alpha.tenant_id) != [], (
        "a credential inside its window must be visible, or the rest of this "
        "test proves nothing"
    )
    assert raw_app_sql(lookup, (ids["expired"],), tenant=alpha.tenant_id) == []
    assert raw_app_sql(lookup, (ids["not_yet"],), tenant=alpha.tenant_id) == []
    assert raw_app_sql(lookup, (ids["revoked"],), tenant=alpha.tenant_id) == []

    # And with no predicate at all -- an endpoint that forgot both the tenant
    # filter and the date filter -- only the live credential comes back.
    everything = raw_app_sql("SELECT public_key FROM tunnel_peers", tenant=alpha.tenant_id)
    assert [row[0] for row in everything] == [live]


def test_a_revoked_credential_cannot_be_resurrected_by_an_update(
    tenants: "TwoTenants",
    a_technician: Callable[..., Dict[str, Any]],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """Clearing ``revoked_at`` from the application role affects zero rows.

    The UPDATE policy carries the same window predicate as the SELECT policy, so
    a revoked credential is invisible to UPDATE too. Re-admitting a technician
    means enrolling a new key, which leaves a row an audit can find -- rather than
    a credential that was quietly turned back on.
    """
    alpha = tenants.alpha
    built = a_technician(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        revoke_peer(session, built["peer"].id, reason="stolen", now=T0)

    raw_app_sql(
        "UPDATE tunnel_peers SET revoked_at = NULL, "
        "valid_until = now() + interval '30 days' WHERE id = %s",
        (built["peer"].id,),
        tenant=alpha.tenant_id,
    )
    with platform_engine.connect() as connection:
        still = connection.execute(
            text("SELECT revoked_at IS NOT NULL FROM tunnel_peers WHERE id = :id"),
            {"id": built["peer"].id},
        ).scalar_one()
    assert still is True
    assert (
        raw_app_sql(
            "SELECT id FROM tunnel_peers WHERE id = %s",
            (built["peer"].id,),
            tenant=alpha.tenant_id,
        )
        == []
    )


def test_a_technician_credential_without_an_expiry_is_refused(
    tenants: "TwoTenants",
    a_network: Callable[..., uuid.UUID],
    make_person: Callable[..., uuid.UUID],
    raw_sql_as: Callable[..., psycopg.Connection],
) -> None:
    """The database refuses to store one, exactly as it refuses an endless guest pass.

    Attempted as the **superuser**, on the provisioning path, which is where such
    a row would otherwise be born and where no policy would have stopped it. A
    hub peer, by contrast, is legitimately open-ended: the house does not stop
    being the house on Friday.
    """
    alpha = tenants.alpha
    network_id = a_network(alpha)
    user_id = make_person(alpha)
    connection = raw_sql_as("postgres")

    with pytest.raises(psycopg.errors.CheckViolation):
        with connection.transaction():
            connection.execute(
                "INSERT INTO tunnel_peers (tenant_id, network_id, peer_kind, user_id, "
                "label, public_key, assigned_ip) "
                "VALUES (%s, %s, 'technician', %s, 'forever', %s, '10.80.0.200')",
                (str(alpha.tenant_id), str(network_id), str(user_id), wg_key()),
            )

    # The same row with a closing time is accepted, so the constraint is about
    # the missing expiry and not about technicians in general.
    with connection.transaction():
        connection.execute(
            "INSERT INTO tunnel_peers (tenant_id, network_id, peer_kind, user_id, "
            "label, public_key, assigned_ip, valid_until) "
            "VALUES (%s, %s, 'technician', %s, 'bounded', %s, '10.80.0.201', "
            "now() + interval '4 hours')",
            (str(alpha.tenant_id), str(network_id), str(user_id), wg_key()),
        )


def test_a_credential_follows_a_live_role_grant(
    tenants: "TwoTenants",
    a_network: Callable[..., uuid.UUID],
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Somebody whose employment grant lapsed last night gets nothing this morning.

    The lookup goes through ``role_assignments``, whose SELECT policy already
    carries the window -- so this inherits guest expiry's machinery for free and
    no code in ``tunnels.py`` had to remember to look at a date.
    """
    alpha = tenants.alpha
    network_id = a_network(alpha)
    lapsed = make_person(
        alpha,
        valid_from=datetime.now(timezone.utc) - timedelta(days=30),
        valid_until=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    household = make_person(alpha, role=Role.FAMILY)

    with db_module.tenant_session(alpha.tenant_id) as session:
        with pytest.raises(TunnelError, match="does not hold a live technician"):
            issue_technician_credential(
                session,
                network_id=network_id,
                user_id=lapsed,
                public_key=wg_key(),
                valid_until=T0 + timedelta(hours=4),
                now=T0,
            )
        # And a family member is not field staff, however live their grant is.
        with pytest.raises(TunnelError, match="does not hold a live technician"):
            issue_technician_credential(
                session,
                network_id=network_id,
                user_id=household,
                public_key=wg_key(),
                valid_until=T0 + timedelta(hours=4),
                now=T0,
            )


def test_a_credentials_window_is_defaulted_and_bounded(
    tenants: "TwoTenants",
    a_network: Callable[..., uuid.UUID],
    make_person: Callable[..., uuid.UUID],
) -> None:
    """"Just make it a year" is what gets typed at 6pm on a Friday.

    So the default is a working day and the ceiling is a month, and asking for
    more is refused with the number in the message rather than silently clamped
    -- a clamp would leave somebody believing they had a credential until March.
    """
    alpha = tenants.alpha
    network_id = a_network(alpha)
    user_id = make_person(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        default = issue_technician_credential(
            session,
            network_id=network_id,
            user_id=user_id,
            public_key=wg_key(),
            valid_from=T0,
            now=T0,
        )
        assert default.valid_until == T0 + tunnels_module.DEFAULT_TECHNICIAN_WINDOW

        with pytest.raises(TunnelError, match="may not run longer"):
            issue_technician_credential(
                session,
                network_id=network_id,
                user_id=user_id,
                public_key=wg_key(),
                valid_from=T0,
                valid_until=T0 + MAX_TECHNICIAN_WINDOW + timedelta(days=1),
                now=T0,
            )
        with pytest.raises(TunnelError, match="must close after it opens"):
            issue_technician_credential(
                session,
                network_id=network_id,
                user_id=user_id,
                public_key=wg_key(),
                valid_from=T0,
                valid_until=T0 - timedelta(hours=1),
                now=T0,
            )


# ================================================== what the registry may hold


def test_the_tunnel_registry_holds_no_private_keys(platform_engine: Engine) -> None:
    """Enumerate the columns. There is nowhere for a private key to live.

    A WireGuard identity's private half is generated on the machine that will use
    it and never travels; this registry holds the public half and a grant. A
    table that stored private keys would be one row whose leak opens every house
    an integrator owns, so the permitted columns are written down here and a new
    one fails this test rather than a code review nobody scheduled.
    """
    with platform_engine.connect() as connection:
        peers = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'tunnel_peers'"
                )
            )
        }
        networks = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'tunnel_networks'"
                )
            )
        }
    assert peers == ALLOWED_PEER_COLUMNS, (
        "unexpected columns on tunnel_peers: "
        f"{sorted(peers - ALLOWED_PEER_COLUMNS)}"
    )
    assert networks == ALLOWED_NETWORK_COLUMNS, (
        "unexpected columns on tunnel_networks: "
        f"{sorted(networks - ALLOWED_NETWORK_COLUMNS)}"
    )
    for column in peers | networks:
        assert "private" not in column, f"{column} sounds like a private key"
        assert "preshared" not in column, f"{column} sounds like a shared secret"

    # And nothing the API can return carries one either.
    assert set(tunnels_module.PeerOut.model_fields) <= (
        ALLOWED_PEER_COLUMNS - {"tenant_id", "created_at", "revoked_at", "revoked_by",
                                "revocation_reason"}
    )


def test_a_private_key_pasted_into_the_public_key_field_is_refused(
    tenants: "TwoTenants", a_network: Callable[..., uuid.UUID]
) -> None:
    """The paste that ends careers, caught by a shape check and a CHECK constraint.

    Both halves of a WireGuard keypair are 44 base64 characters, so length alone
    cannot tell them apart -- but an SSH key, a PEM block, a fingerprint or a
    truncated paste all can be, and those are what actually turn up in this
    field. The message says which mistake it probably is.
    """
    alpha = tenants.alpha
    with db_module.tenant_session(alpha.tenant_id) as session:
        for bad in (
            "-----BEGIN OPENSSH PRIVATE KEY-----",
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample",
            "too-short",
            "",
            wg_key()[:-1],
        ):
            with pytest.raises(TunnelError, match="not a WireGuard public key"):
                create_network(
                    session,
                    name=f"bad-{uuid.uuid4().hex[:6]}",
                    endpoint_host="tunnel.example",
                    public_key=bad,
                    address_range="10.90.0.0/24",
                    now=T0,
                )


def test_an_unusable_address_range_is_refused_at_registration(
    tenants: "TwoTenants",
) -> None:
    """Parsed when the network is registered, not when somebody is on a doorstep."""
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        with pytest.raises(TunnelError, match="is not a network"):
            create_network(
                session,
                name="bad-range",
                endpoint_host="tunnel.example",
                public_key=wg_key(),
                address_range="not-a-cidr",
                now=T0,
            )


# =========================================================== address hygiene


def test_a_revoked_peers_address_is_not_handed_to_the_next_technician(
    tenants: "TwoTenants",
    a_technician: Callable[..., Dict[str, Any]],
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """Yesterday's firewall log must keep meaning what it said.

    Recycling 10.80.0.3 the afternoon after revoking it would make every earlier
    log line ambiguous, and an audit trail nobody can rely on is worse than none.
    The allocator therefore asks the connection that can still see revoked peers
    -- the app role deliberately cannot -- which is also what stops it colliding
    with the unique constraint, since the constraint sees everything.
    """
    alpha = tenants.alpha
    built = a_technician(alpha)
    old_address = built["peer"].assigned_ip

    with db_module.tenant_session(alpha.tenant_id) as session:
        revoke_peer(session, built["peer"].id, reason="job finished", now=T0)
        replacement = issue_technician_credential(
            session,
            network_id=built["network_id"],
            user_id=make_person(alpha, display_name="Second Technician"),
            public_key=wg_key(),
            valid_from=T0,
            valid_until=T0 + timedelta(hours=6),
            now=T0,
        )
    assert replacement.assigned_ip != old_address

    with platform_engine.connect() as connection:
        addresses = [
            str(row[0])
            for row in connection.execute(
                text("SELECT host(assigned_ip) FROM tunnel_peers ORDER BY created_at")
            )
        ]
    assert len(addresses) == len(set(addresses)), "an address was handed out twice"


def test_a_full_address_range_is_an_error_rather_than_a_collision(
    tenants: "TwoTenants",
    a_network: Callable[..., uuid.UUID],
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Running out of addresses says so, instead of failing on a unique index."""
    alpha = tenants.alpha
    # /29 gives six hosts; the first is the concentrator's, so five are issuable.
    network_id = a_network(alpha, cidr="10.81.0.0/29")
    user_id = make_person(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        for index in range(5):
            issue_technician_credential(
                session,
                network_id=network_id,
                user_id=user_id,
                public_key=wg_key(),
                label=f"tech-{index}",
                valid_from=T0,
                valid_until=T0 + timedelta(hours=1),
                now=T0,
            )
        with pytest.raises(TunnelError, match="no free address"):
            issue_technician_credential(
                session,
                network_id=network_id,
                user_id=user_id,
                public_key=wg_key(),
                valid_from=T0,
                valid_until=T0 + timedelta(hours=1),
                now=T0,
            )


# ================================================================ the record


def test_a_support_session_needs_a_reason_and_the_household_can_read_it(
    tenants: "TwoTenants",
    a_technician: Callable[..., Dict[str, Any]],
    token_for: Callable[..., str],
    client: TestClient,
) -> None:
    """"Somebody was in your network at 02:40" is a sentence a customer may ask about.

    An optional reason field is one that is empty on precisely the rows anybody
    ever asks about, so it is required. And the session list is the one route in
    this module readable with READ_TENANT rather than MANAGE_TENANT: the point of
    recording a visit is that the people who live there can see it happened.
    """
    alpha = tenants.alpha
    built = a_technician(alpha)
    admin = {"Authorization": f"Bearer {token_for(alpha)}"}
    household = {"Authorization": f"Bearer {token_for(alpha, role=Role.OWNER)}"}

    with db_module.tenant_session(alpha.tenant_id) as session:
        with pytest.raises(TunnelError, match="needs a reason"):
            open_support_session(
                session, peer_id=built["peer"].id, hub_id=alpha.hub_id, reason="  "
            )

    opened = client.post(
        "/v1/tunnels/sessions",
        json={
            "peer_id": str(built["peer"].id),
            "hub_id": str(alpha.hub_id),
            "reason": "investigating a stuck pump schedule",
            "ticket_ref": "VEY-9001",
        },
        headers=admin,
    )
    assert opened.status_code == 201, opened.text
    session_id = opened.json()["id"]

    seen = client.get("/v1/tunnels/sessions", headers=household)
    assert seen.status_code == 200
    assert [row["reason"] for row in seen.json()] == [
        "investigating a stuck pump schedule"
    ]
    assert seen.json()[0]["hub_serial"] == "alpha-hub-0001"

    closed = client.post(f"/v1/tunnels/sessions/{session_id}/close", headers=admin)
    assert closed.status_code == 200
    assert closed.json()["closed_at"] is not None

    with db_module.tenant_session(alpha.tenant_id) as session:
        assert close_session(session, uuid.UUID(session_id)) is False

    # The household may read; it may not enrol anybody.
    assert client.get("/v1/tunnels/peers", headers=household).status_code == 403


def test_nothing_in_the_tunnel_surface_reaches_through_the_tunnel(
    tenants: "TwoTenants", a_technician: Callable[..., Dict[str, Any]]
) -> None:
    """This module decides *who may connect*. It never carries an instruction.

    The distinction matters because "remote access" is where rule 1 usually dies:
    a service that can open a tunnel is one small commit away from a service that
    can send something down it. Every route here reads or writes the registry,
    and none of them takes a hub id together with anything a hub could do.
    """
    for route in tunnels_module.router.routes:
        path = getattr(route, "path", "")
        assert "/exec" not in path
        assert "/proxy" not in path
        assert "/connect" not in path
        assert "/shell" not in path

    # The only route that names a hub at all is the session record, and the most
    # it can say about that hub is that somebody visited it and why.
    assert set(tunnels_module.SessionIn.model_fields) == {
        "peer_id",
        "hub_id",
        "reason",
        "ticket_ref",
    }


# ================================================================== isolation


def test_the_tunnel_tables_are_isolated_at_the_database(
    tenants: "TwoTenants",
    a_technician: Callable[..., Dict[str, Any]],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """One integrator cannot read another's allow-list, at the database.

    This is the table whose contents decide who may reach into a house, so the
    check is made through bare psycopg as ``veyviz_app`` with no predicate at
    all, and against two populated tenants -- otherwise "zero rows" would be
    indistinguishable from an empty schema.
    """
    alpha_built = a_technician(tenants.alpha)
    beta_built = a_technician(tenants.beta)
    for built in (alpha_built, beta_built):
        with db_module.tenant_session(built["tenant"].tenant_id) as session:
            open_support_session(
                session,
                peer_id=built["peer"].id,
                hub_id=built["tenant"].hub_id,
                reason="commissioning visit",
                now=T0,
            )

    with platform_engine.connect() as connection:
        for table in TUNNEL_TABLES:
            assert (
                connection.execute(
                    text(f"SELECT count(DISTINCT tenant_id) FROM {table}")
                ).scalar_one()
                == 2
            ), f"{table} does not hold two integrators' rows"

    for table in TUNNEL_TABLES:
        rows_a = raw_app_sql(
            f"SELECT tenant_id FROM {table}", tenant=tenants.alpha.tenant_id
        )
        rows_b = raw_app_sql(f"SELECT tenant_id FROM {table}", tenant=tenants.beta.tenant_id)
        assert rows_a and rows_b
        assert {row[0] for row in rows_a} == {tenants.alpha.tenant_id}
        assert {row[0] for row in rows_b} == {tenants.beta.tenant_id}

    # Beta holding Alpha's public key learns nothing from it: the authorisation
    # query is scoped by the policy, not by the network id it was handed.
    with db_module.tenant_session(tenants.beta.tenant_id) as session:
        decision = authorize_peer(
            session,
            network_id=alpha_built["network_id"],
            public_key=alpha_built["tech_key"],
        )
        assert decision.allowed is False
        assert list_peers(session, network_id=alpha_built["network_id"]) == []


def test_a_peer_cannot_be_enrolled_into_another_tenant(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """``WITH CHECK``: nobody plants a key on somebody else's concentrator."""
    connection = raw_sql_as("veyviz_app")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connection.transaction():
            connection.execute(
                "SELECT set_config('veyviz.tenant_id', %s, true)",
                (str(tenants.alpha.tenant_id),),
            )
            connection.execute(
                "INSERT INTO tunnel_networks (tenant_id, name, endpoint_host, "
                "public_key, address_range) VALUES (%s, 'planted', 'x.example', "
                "%s, '10.99.0.0/24')",
                (str(tenants.beta.tenant_id), wg_key()),
            )
