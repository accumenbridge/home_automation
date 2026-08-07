"""The assembled service, as opposed to ten subsets of it.

Every other file in this suite builds a ``FastAPI`` out of the routers it needs
and proves something about those. That is the right way to test a module and it
leaves one thing untested: the union. A path collision between two modules, a
router that was written and never mounted, a response field somewhere in the
fleet surface that reads as a command -- none of those are visible from inside a
subset, and all of them are visible from here.

So this file asserts about ``cloud.app.create_app()`` and nothing else. It is the
only place in the suite where the object under test is the same object
``uvicorn cloud.app:app`` serves.

Two of these tests need a database and the rest do not, which is deliberate: the
structural claims -- what is mounted, that nothing is spelled like a control path
-- must be answerable by somebody who has just cloned the repository, and a
structural test that needed PostgreSQL to run would be a structural test that
stopped being run.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Dict, List, Set, Tuple

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from cloud import app as app_module
from cloud import db as db_module
from cloud.app import AppSettings, create_app
from cloud.tests.conftest import DatabaseHandle, TwoTenants

#: Same list, same reasoning, as ``test_fleet.py``: words that would mean this
#: service had grown a way to switch something in a house. Duplicated rather than
#: imported because the two tests must be able to disagree -- if somebody relaxes
#: one list to get a rename through, the other still fails, and a shared constant
#: would let one edit weaken both claims at once.
ACTUATION_WORDS: Tuple[str, ...] = (
    "actuate",
    "command",
    "desired_state",
    "dim",
    "geyser",
    "load",
    "lock",
    "pump",
    "relay",
    "setpoint",
    "switch",
    "toggle",
    "turn_on",
    "turn_off",
    "unlock",
)

_ACTUATION_PATTERN = re.compile(
    r"(?<![a-z])(" + "|".join(ACTUATION_WORDS) + r")(?![a-z])"
)

#: Paths anyone may call without a token. Everything else must refuse an
#: anonymous caller. Login obviously; public branding because a login screen has
#: to know whose logo to draw *before* anybody has logged in; the two probes
#: because a load balancer does not hold credentials.
PUBLIC_PATHS: Set[str] = {
    "/v1/auth/login",
    "/v1/branding/{slug}",
    "/healthz",
    "/readyz",
}

#: Paths authenticated by a hub credential rather than by a user session. These
#: are the outbound-only surface ``hub/veyviz_agent/cloud.py`` talks to.
HUB_PATHS: Set[str] = {
    "/v1/ingest",
    "/v1/heartbeat",
    "/v1/clips",
    "/v1/fleet/offer",
    "/v1/fleet/report",
}


@pytest.fixture()
def inert_app() -> FastAPI:
    """The composed application with every startup side effect switched off.

    No database configuration, no signing key installed from the environment, no
    sweeper. Building it is pure assembly, so these tests say something about the
    routing table rather than about whichever cluster happens to be running.
    """
    return create_app(
        AppSettings(
            configure_database=False,
            configure_auth=False,
            run_scheduler=False,
        )
    )


def _routes(application: FastAPI) -> List[Dict[str, Any]]:
    """``{path, method, name}`` for every operation the application really serves.

    Walked off the route objects rather than off the OpenAPI document, and the
    difference matters twice. The document is a dict keyed by path and then by
    method, so two handlers registered on the same path and method collapse into
    one entry -- a duplicate-route test written against it could not fail. And a
    route with ``include_in_schema=False`` is absent from the document entirely
    while being perfectly reachable, which is the shape an endpoint takes when
    somebody wants it not to be advertised.

    ``include_router`` wraps each mounted router, so the top level holds a mix of
    wrappers and the application's own routes; ``original_router`` unwraps one
    level, which is all this service nests.
    """
    found: List[Dict[str, Any]] = []
    leaves: List[Any] = []
    for route in application.routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            leaves.extend(included.routes)
        else:
            leaves.append(route)
    for route in leaves:
        if not isinstance(route, APIRoute):
            continue  # /openapi.json, /docs and friends
        for method in sorted(route.methods):
            found.append(
                {"path": route.path, "method": method, "name": route.name}
            )
    return found


# ------------------------------------------------------ what is actually served


def test_every_api_module_is_either_mounted_or_named() -> None:
    """``ROUTER_MODULES`` and ``cloud/api`` may not silently drift apart.

    Both directions are failures and they fail differently. A module in the
    package but missing from the tuple is a surface somebody wrote, tested and
    never shipped -- the endpoint 404s in production and passes in its own test
    file. A name in the tuple with no module behind it is a service that will not
    boot. Discovery would fix the first and hide the second; a hand-written list
    would fix the second and hide the first. Asserting they are equal is the only
    version that catches both, and it costs one line in a diff when a module is
    added, which is exactly where that decision belongs.
    """
    discovered = set(app_module.discover_router_modules())
    mounted = set(app_module.ROUTER_MODULES)
    assert discovered == mounted, (
        "cloud/api and cloud.app.ROUTER_MODULES disagree -- "
        f"in the package but not served: {sorted(discovered - mounted)}; "
        f"named but not in the package: {sorted(mounted - discovered)}"
    )
    # Mount order is meaningful (FastAPI matches first) so the tuple may not
    # contain a name twice, which a set comparison alone would not notice.
    assert len(app_module.ROUTER_MODULES) == len(mounted)


def test_the_composed_app_has_no_duplicate_routes(inert_app: FastAPI) -> None:
    """No two modules claim the same method and path.

    FastAPI resolves a collision by first-match rather than by complaining, so a
    second handler on the same path is dead code that looks live. Nobody can see
    that from inside either module.
    """
    seen: Dict[Tuple[str, str], int] = {}
    for route in _routes(inert_app):
        key = (route["method"], route["path"])
        seen[key] = seen.get(key, 0) + 1
    duplicates = [key for key, count in seen.items() if count > 1]
    assert duplicates == [], f"two handlers share these: {duplicates}"

    # Cross-check against the document, which collapses a collision instead of
    # reporting one: if these two numbers ever disagree, something is served that
    # the OpenAPI schema does not describe, or two things share one description.
    document = inert_app.openapi()
    documented = sum(len(operations) for operations in document["paths"].values())
    assert documented == len(seen), (
        f"{len(seen)} operations are served but {documented} are documented"
    )


def test_the_openapi_document_builds(inert_app: FastAPI) -> None:
    """Every response model in the service can actually be rendered.

    A model FastAPI cannot serialise raises at first request rather than at
    import, so a surface nobody exercised in a test would fail in production on
    its first call. Generating the schema touches all of them at once.
    """
    document = inert_app.openapi()
    assert document["info"]["title"] == app_module.SERVICE_TITLE
    assert len(document["paths"]) >= 40, "most of the service is missing"


def test_the_whole_surface_is_reachable_from_the_composed_app(
    inert_app: FastAPI,
) -> None:
    """A representative endpoint from every mounted module is present.

    Named individually rather than counted, because a count goes green when one
    module disappears and another grows two endpoints.
    """
    paths = {route["path"] for route in _routes(inert_app)}
    for expected in (
        "/v1/auth/login",  # auth
        "/v1/tenant/users",  # tenants
        "/v1/branding/{slug}",  # branding
        "/v1/ingest",  # ingest
        "/v1/heartbeat",  # heartbeat
        "/v1/alerts",  # alerts
        "/v1/fleet/rollouts",  # fleet
        "/v1/backups",  # backup
        "/v1/billing/invoices",  # billing
        "/v1/tunnels/peers",  # tunnels
    ):
        assert expected in paths, f"{expected} is not served by the composed app"


# --------------------------------------------------------------- rule 1, again


def test_no_route_on_the_served_app_can_actuate_a_load(inert_app: FastAPI) -> None:
    """The contract's actuation walk, over the application rather than the modules.

    ``test_fleet.py::test_no_endpoint_can_actuate_a_load`` makes this claim about
    every module in ``cloud.api``. This makes it about the routing table that is
    actually served, which is a slightly different set: a module could export a
    clean router and the application could mount something else, and the probes
    added in ``cloud/app.py`` itself are in this set and not in that one.
    """
    offenders: List[str] = []
    for route in _routes(inert_app):
        found = _ACTUATION_PATTERN.search(route["path"].lower())
        if found is not None:
            offenders.append(f"{route['method']} {route['path']} -> {found.group(1)}")
    assert offenders == [], "these look like a control path: " + "; ".join(offenders)

    # And no operation anywhere in the document returns a field spelled like a
    # command. The path is what a reviewer reads; the response body is what a hub
    # would have to obey.
    document = inert_app.openapi()
    for name, schema in document.get("components", {}).get("schemas", {}).items():
        for field in (schema.get("properties") or {}):
            found = _ACTUATION_PATTERN.search(field.lower())
            assert found is None, f"{name}.{field} reads as a command"


def test_the_app_defines_no_endpoint_of_its_own_beyond_the_probes(
    inert_app: FastAPI,
) -> None:
    """``cloud/app.py`` assembles; it does not add product surface.

    The moment this file starts defining endpoints, the actuation walk over
    ``cloud.api`` stops covering the whole service -- and that walk is the named
    test from the phase contract.
    """
    own = {
        route["path"]
        for route in _routes(inert_app)
        if not route["path"].startswith("/v1/")
    }
    assert own == {"/healthz", "/readyz"}


def test_every_non_public_route_refuses_an_anonymous_caller(
    inert_app: FastAPI,
) -> None:
    """No endpoint answers without a credential except the ones that must.

    This is a *routing* claim, not an authorisation one -- the individual modules
    prove who may do what. What it catches is the endpoint whose author forgot the
    ``Depends(current_principal)`` altogether, which no test of that module would
    notice because that test always sends a token.

    Only 401 and 403 count as a refusal. A 422 is deliberately *not* accepted:
    FastAPI validates the request body before it resolves dependencies, so an
    endpoint that answered 422 to an anonymous caller would be one that told an
    unauthenticated stranger the shape of its input, and would be indistinguishable
    from one that had no authentication dependency at all.
    """
    unprotected: List[str] = []
    checked = 0
    with TestClient(inert_app) as client:
        for route in _routes(inert_app):
            path, method = route["path"], route["method"]
            if path in PUBLIC_PATHS:
                continue
            # Substitute something well-formed for every path parameter so that a
            # refusal is never merely "that is not a uuid".
            concrete = re.sub(
                r"\{[^}]+\}", "00000000-0000-0000-0000-000000000000", path
            )
            checked += 1
            response = client.request(method, concrete, json={})
            if response.status_code not in (401, 403):
                unprotected.append(f"{method} {path} -> {response.status_code}")
    assert unprotected == [], "these answered an anonymous caller: " + "; ".join(
        unprotected
    )
    # Without this the test passes just as happily against an empty routing
    # table, which is the shape every vacuous test takes.
    assert checked >= 45, f"only {checked} routes were probed; the app looks empty"


def test_the_hub_facing_surface_is_the_one_the_agent_knows_about() -> None:
    """The paths a house posts to are exactly the ones the hub module targets.

    ``hub/veyviz_agent/cloud.py`` defaults its transport to ``/v1/ingest`` and has
    no receive side at all. If this service ever renamed that path, every hub in
    the field would queue forever and the failure would look like an outage
    rather than like a rename.
    """
    application = create_app(
        AppSettings(configure_database=False, configure_auth=False, run_scheduler=False)
    )
    paths = {route["path"] for route in _routes(application)}
    assert HUB_PATHS <= paths
    assert "/v1/ingest" in paths


# ------------------------------------------------------------ startup wiring


def test_importing_the_app_module_configures_nothing(
    test_database: DatabaseHandle,
) -> None:
    """Importing ``cloud.app`` must not touch the process-wide database settings.

    The whole suite depends on this. ``conftest`` points ``cloud.db`` at a
    throwaway database; an import that re-read ``VEYVIZ_DATABASE_URL`` would
    silently move every later test onto whatever cluster the developer's shell
    happened to name, and the isolation tests would then be proving something
    about the wrong database -- or, worse, passing against an empty one.
    """
    import importlib

    before = db_module.current_settings()
    importlib.reload(app_module)
    after = db_module.current_settings()
    assert after == before
    assert after.app_url == test_database.app_url


def test_readyz_reports_the_database_it_can_actually_reach(
    test_database: DatabaseHandle,
) -> None:
    """``/readyz`` connects as ``veyviz_app``, which is what requests use.

    Run against the real cluster: a readiness probe that was mocked would go
    green on a deployment whose application role had no grants at all, which is
    precisely the deployment it exists to catch.
    """
    application = create_app(
        AppSettings(configure_database=False, configure_auth=False, run_scheduler=False)
    )
    with TestClient(application) as client:
        body = client.get("/readyz").json()
        health = client.get("/healthz").json()
    assert body == {"status": "ok", "database": True, "detail": None}
    assert health["status"] == "ok"


def test_readyz_goes_red_when_the_database_is_unreachable() -> None:
    """And it must not raise, or the probe itself becomes the outage.

    Points the app role at a database that does not exist. The 200-with-a-false
    is on purpose: an orchestrator reads the body, and a 500 here would be
    indistinguishable from the application being broken in some other way.
    """
    previous = db_module.current_settings()
    try:
        db_module.configure(
            previous,
            app_url=db_module.build_url(database="veyviz_no_such_database_ever"),
        )
        application = create_app(
            AppSettings(
                configure_database=False, configure_auth=False, run_scheduler=False
            )
        )
        with TestClient(application) as client:
            body = client.get("/readyz").json()
        assert body["status"] == "unavailable"
        assert body["database"] is False
    finally:
        db_module.configure(previous)


@pytest.mark.asyncio
async def test_the_sweeper_keeps_running_after_a_failed_sweep() -> None:
    """A scheduler that dies leaves a service that looks healthy and is not.

    The heartbeat sweep is how "miss two check-ins and the customer is told"
    actually happens. If one bad sweep could kill the task, the service would
    keep answering requests, keep looking green, and quietly stop keeping the
    promise -- which is the exact failure ``heartbeat.py`` exists to prevent,
    reintroduced one layer up.
    """
    sweeper = app_module.Sweeper(interval_s=3600)

    calls: List[int] = []

    def _explode() -> Dict[str, Any]:
        calls.append(1)
        raise RuntimeError("the database went away mid-sweep")

    import cloud.api.heartbeat as heartbeat_module

    original = heartbeat_module.sweep_every_tenant
    heartbeat_module.sweep_every_tenant = _explode  # type: ignore[assignment]
    try:
        assert await sweeper.sweep_once() == {}
        assert await sweeper.sweep_once() == {}
    finally:
        heartbeat_module.sweep_every_tenant = original  # type: ignore[assignment]

    assert len(calls) == 2, "the second sweep did not happen"
    assert sweeper.failures == 2
    assert "RuntimeError" in (sweeper.last_error or "")


@pytest.mark.asyncio
async def test_the_sweeper_actually_sweeps_every_tenant(
    tenants: TwoTenants,
) -> None:
    """One pass over a real two-tenant database, through the scheduler's path.

    Not a mock: the sweeper's whole job is to call into ``heartbeat`` with no
    tenant context of its own and let that module open one session per tenant.
    A test that stubbed ``sweep_every_tenant`` would prove the ``asyncio``
    plumbing and nothing about the promise.
    """
    sweeper = app_module.Sweeper(interval_s=3600)
    results = await sweeper.sweep_once()
    assert sweeper.failures == 0
    assert {tenants.alpha.tenant_id, tenants.beta.tenant_id} <= set(results)


def test_the_scheduler_can_be_switched_off_for_a_web_replica() -> None:
    """Because N replicas must not sweep N times a minute.

    Deduplication makes the duplicate sweeps harmless rather than correct; the
    switch is what makes the deployment deliberate. See ``docs/phase-4-review.md``.
    """
    settings = AppSettings(
        configure_database=False, configure_auth=False, run_scheduler=False
    )
    application = create_app(settings)
    with TestClient(application) as client:
        assert client.get("/healthz").status_code == 200
        assert application.state.sweeper is None


def test_the_scheduler_is_started_and_stopped_by_the_lifespan() -> None:
    """And stopped, which is the half that is easy to forget.

    A sweeper left running after shutdown holds a database connection open past
    the point the process claims to have released it, and in a test suite that is
    a hang rather than an error.
    """
    application = create_app(
        AppSettings(
            configure_database=False,
            configure_auth=False,
            run_scheduler=True,
            sweep_interval_s=3600,
        )
    )
    with TestClient(application) as client:
        assert client.get("/healthz").status_code == 200
        sweeper = application.state.sweeper
        assert sweeper is not None
        assert sweeper._task is not None
    assert sweeper._task is None, "the sweeper outlived the application"


@pytest.mark.slow
@pytest.mark.asyncio
async def test_the_sweeper_sweeps_repeatedly_on_its_own_interval() -> None:
    """The loop is the product promise; ``sweep_once`` alone is not.

    A sweeper that ran exactly once at startup would tell a customer monitoring
    was down for whichever hub happened to be silent at boot, and then never
    again.

    This one really does spend a couple of seconds of host time, and it is the
    only test in the repository that does. The floor on the interval is there so
    that a misconfigured zero cannot become a busy loop against a database shared
    by every integrator, and testing the loop therefore means waiting for it --
    the alternative is a test-only fast path in production code, which proves the
    fast path.
    """
    import cloud.api.heartbeat as heartbeat_module

    calls: List[int] = []

    def _count() -> Dict[str, Any]:
        calls.append(1)
        return {}

    sweeper = app_module.Sweeper(interval_s=app_module.MIN_SWEEP_INTERVAL_S)
    original = heartbeat_module.sweep_every_tenant
    heartbeat_module.sweep_every_tenant = _count  # type: ignore[assignment]
    try:
        await sweeper.start()
        for _ in range(60):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.1)
        await sweeper.stop()
    finally:
        heartbeat_module.sweep_every_tenant = original  # type: ignore[assignment]

    assert len(calls) >= 2, f"the loop swept {len(calls)} time(s)"
    assert sweeper.sweeps == len(calls)
    # And it really stopped: nothing more happens after stop() returned.
    settled = len(calls)
    await asyncio.sleep(1.5)
    assert len(calls) == settled


def test_the_sweep_interval_has_a_floor() -> None:
    """A zero or negative interval would be a busy loop against PostgreSQL.

    Which takes down the database rather than the replica, and the database is
    the one thing every integrator on the platform shares.
    """
    assert app_module.Sweeper(interval_s=0).interval_s == app_module.MIN_SWEEP_INTERVAL_S
    assert (
        app_module.Sweeper(interval_s=-30).interval_s == app_module.MIN_SWEEP_INTERVAL_S
    )
    assert app_module.Sweeper(interval_s=90).interval_s == 90.0


# --------------------------------------------------------------- configuration


def test_startup_settings_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every startup decision is an environment variable, with a stated default.

    The defaults matter as much as the parsing. ``VEYVIZ_MIGRATE_ON_START``
    defaults to *off*: a fleet whose replicas all migrate on boot is a fleet
    racing itself through the schema, and the advisory lock in the runner turns
    that race into a slow rollout rather than a corrupt one -- but a deploy step
    is still the right place for it.
    """
    for name in (
        "VEYVIZ_MIGRATE_ON_START",
        "VEYVIZ_SCHEDULER",
        "VEYVIZ_SWEEP_INTERVAL_S",
        "VEYVIZ_CORS_ORIGINS",
    ):
        monkeypatch.delenv(name, raising=False)
    defaults = app_module.app_settings_from_env()
    assert defaults.migrate_on_start is False
    assert defaults.run_scheduler is True
    assert defaults.cors_origins == ()
    assert defaults.sweep_interval_s == app_module.DEFAULT_SWEEP_INTERVAL_S

    monkeypatch.setenv("VEYVIZ_MIGRATE_ON_START", "yes")
    monkeypatch.setenv("VEYVIZ_SCHEDULER", "0")
    monkeypatch.setenv("VEYVIZ_SWEEP_INTERVAL_S", "15")
    monkeypatch.setenv(
        "VEYVIZ_CORS_ORIGINS", "https://console.example.test, https://a.example.test"
    )
    configured = app_module.app_settings_from_env()
    assert configured.migrate_on_start is True
    assert configured.run_scheduler is False
    assert configured.sweep_interval_s == 15.0
    assert configured.cors_origins == (
        "https://console.example.test",
        "https://a.example.test",
    )


def test_cors_is_off_unless_an_origin_is_named() -> None:
    """There is no wildcard here, and no CORS at all by default.

    ``allow_origins=["*"]`` with credentials is not a configuration, it is a
    vulnerability with a checkbox: any page on the internet could then make
    authenticated calls with a logged-in integrator's cookie. The phone client is
    native and needs none of this; a browser console names itself.
    """
    from starlette.middleware.cors import CORSMiddleware

    def _has_cors(application: FastAPI) -> bool:
        return any(m.cls is CORSMiddleware for m in application.user_middleware)

    bare = create_app(
        AppSettings(configure_database=False, configure_auth=False, run_scheduler=False)
    )
    assert not _has_cors(bare)

    allowed = create_app(
        AppSettings(
            configure_database=False,
            configure_auth=False,
            run_scheduler=False,
            cors_origins=("https://console.example.test",),
        )
    )
    assert _has_cors(allowed)
    with TestClient(allowed) as client:
        response = client.options(
            "/v1/auth/login",
            headers={
                "Origin": "https://console.example.test",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert (
            response.headers["access-control-allow-origin"]
            == "https://console.example.test"
        )
        # A different origin is not answered, wildcard or otherwise.
        refused = client.options(
            "/v1/auth/login",
            headers={
                "Origin": "https://evil.example.test",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert "access-control-allow-origin" not in refused.headers


def test_the_container_startup_path_works_against_a_real_cluster(
    test_database: DatabaseHandle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Boot the app the way the image does: configure from env, migrate, serve.

    This is the one test that exercises what ``docker compose up`` actually runs.
    Every other test in this file switches the startup side effects off so that
    it can say something about routing; this one leaves them on, points the
    environment at the throwaway database, and checks the service comes up ready.

    Migrating here is a no-op -- ``conftest`` already applied every file -- and
    that is the assertion: the runner's ledger means a second boot against a
    migrated database applies nothing rather than failing or re-running DDL.
    """
    previous = db_module.current_settings()
    monkeypatch.setenv("VEYVIZ_DATABASE_URL", test_database.app_url)
    monkeypatch.setenv("VEYVIZ_ADMIN_DATABASE_URL", test_database.admin_url)
    monkeypatch.setenv("VEYVIZ_PLATFORM_DATABASE_URL", test_database.platform_url)
    monkeypatch.setenv("VEYVIZ_SESSION_SECRET", "x" * 40)

    from cloud.migrations import applied_versions

    before = applied_versions(test_database.platform_url)
    try:
        application = create_app(
            AppSettings(
                configure_database=True,
                configure_auth=True,
                migrate_on_start=True,
                run_scheduler=False,
            )
        )
        with TestClient(application) as client:
            assert client.get("/readyz").json()["database"] is True
            # And the signing key really was installed from the environment,
            # rather than left as the ephemeral per-process one.
            from cloud.api.auth import current_auth_settings

            assert current_auth_settings().secret == b"x" * 40
    finally:
        db_module.dispose()
        db_module.configure(previous)

    assert applied_versions(test_database.platform_url) == before
