"""The one composed ASGI application. ``uvicorn cloud.app:app``.

WHY THIS FILE HAD TO EXIST BEFORE THE PHASE COULD BE CALLED FINISHED
--------------------------------------------------------------------
Every module under ``cloud/api`` exports an ``APIRouter``, and until this file
was written every *test* assembled its own ``FastAPI`` out of the two or three
routers it happened to care about. That is a good way to test a module and a bad
way to ship a service: ten subsets of the surface were each proven to work, and
the union of them -- the thing a customer's phone actually talks to -- had never
once been built. A path collision between two modules, a dependency one router
installs that another silently relies on, a startup step nobody owns because
every test fixture did it by hand: none of those can be seen from inside a
subset. ``cloud/tests/test_app.py`` builds the union and looks.

WHAT STARTS UP, AND WHAT DELIBERATELY DOES NOT
----------------------------------------------
Configuration happens in the **lifespan**, never at import. Importing this module
must be free of side effects, because ``cloud/tests/conftest.py`` points
``cloud.db`` at a throwaway database and an import that reconfigured the process
from the environment would tear that down from underneath the suite. So
``app = create_app()`` below builds an application object and touches nothing
else; the database, the signing key and the scheduler are all wired when the
server actually starts.

THE SCHEDULER, AND THE HONEST CAVEAT ABOUT IT
---------------------------------------------
Two of this service's promises are not requests. "Miss two check-ins and the
customer is told monitoring is down" only happens if something notices the
silence, and an escalation chain only escalates if something dispatches the next
step when nobody acknowledged the last one. Both are
:func:`cloud.api.heartbeat.sweep_every_tenant`, which is why it is the single job
here -- ``sweep`` finishes by calling :func:`cloud.api.alerts.dispatch_due`.

Running that job inside the API process is right for one replica and wrong for
several: N replicas would sweep N times a minute. It is safe rather than
duplicative -- ``open_alert`` deduplicates on ``dedupe_key`` and ``dispatch_due``
takes its rows ``FOR UPDATE SKIP LOCKED``, so the second sweeper finds nothing to
do -- but "safe" is not "designed". A real deployment sets
``VEYVIZ_SCHEDULER=0`` on the web replicas and runs one worker with it on; see
``docs/phase-4-review.md``, which says so where somebody deploying this will read
it rather than only here.

CONTROL STILL DOES NOT TRAVERSE THE CLOUD
-----------------------------------------
This file mounts routers; it does not add endpoints of its own beyond two
liveness probes that touch no house. ``/healthz`` answers without a database so
that an orchestrator can tell "the process is wedged" from "the database is
down", and ``/readyz`` answers only if a connection can actually be made -- a
replica that cannot reach PostgreSQL must be taken out of the load balancer
rather than left to serve 500s.

``cloud/tests/test_fleet.py::test_no_endpoint_can_actuate_a_load`` walks every
module in ``cloud.api``; ``cloud/tests/test_app.py`` walks the routes of the
assembled application, which is the same claim made about the thing that is
actually served.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import pkgutil
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, Final, List, Optional, Tuple

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import text

from cloud import db as db_module

_LOG = logging.getLogger("veyviz.cloud.app")

__all__ = [
    "ROUTER_MODULES",
    "AppSettings",
    "app_settings_from_env",
    "create_app",
    "discover_router_modules",
    "load_routers",
    "Sweeper",
    "DEFAULT_SWEEP_INTERVAL_S",
    "MIN_SWEEP_INTERVAL_S",
    "app",
    "main",
]

#: The routers this service serves, in mount order. Written out rather than
#: discovered, and that is the point: a module dropped into ``cloud/api`` is not
#: on the internet until somebody adds a line here, in a diff a reviewer sees.
#: ``cloud/tests/test_app.py::test_every_api_module_is_either_mounted_or_named``
#: fails if the package and this tuple disagree, so the deliberate choice cannot
#: be made by accident in either direction -- a new module is neither silently
#: exposed nor silently forgotten.
ROUTER_MODULES: Final[Tuple[str, ...]] = (
    "auth",
    "tenants",
    "branding",
    "ingest",
    "heartbeat",
    "alerts",
    "fleet",
    "backup",
    "billing",
    "tunnels",
)

#: Service title and version, as they appear in the OpenAPI document.
SERVICE_TITLE: Final[str] = "Veyviz Cloud"
SERVICE_VERSION: Final[str] = "4.0"

#: Default seconds between heartbeat sweeps. Well under the shortest sensible
#: hub cadence, because the sweep decides *when* a customer is told monitoring
#: stopped and a sweep interval is added to that delay.
DEFAULT_SWEEP_INTERVAL_S: Final[float] = 60.0

#: Floor on the sweep interval. A misconfigured zero would otherwise be a loop
#: that opens a transaction per tenant as fast as PostgreSQL can answer, which
#: takes the database down rather than the service -- and the database is shared
#: by every integrator on the platform.
MIN_SWEEP_INTERVAL_S: Final[float] = 1.0


def _flag(name: str, default: bool) -> bool:
    """An environment variable read as a boolean, with an explicit default."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class AppSettings:
    """What the process does when it starts. Every field is a startup decision.

    Attributes:
        configure_database: call :func:`cloud.db.configure` from the environment
            during the lifespan. ``False`` leaves whatever the caller already
            configured in place, which is what the test suite needs.
        configure_auth: install the session signing key from the environment.
        migrate_on_start: apply ``cloud/migrations`` before serving. Convenient
            for a single-container demo stack and wrong for a real fleet, where
            migrations are a deploy step run once rather than a race between
            however many replicas came up at the same moment.
        run_scheduler: run the heartbeat sweep in this process. See the module
            docstring for why exactly one replica should.
        sweep_interval_s: seconds between sweeps.
        cors_origins: exact origins allowed to call the API from a browser.
            Empty means no CORS middleware at all. There is no wildcard here on
            purpose: ``*`` with credentials is not a configuration, it is a
            vulnerability with a checkbox.
    """

    configure_database: bool = True
    configure_auth: bool = True
    migrate_on_start: bool = False
    run_scheduler: bool = True
    sweep_interval_s: float = DEFAULT_SWEEP_INTERVAL_S
    cors_origins: Tuple[str, ...] = ()


def app_settings_from_env() -> AppSettings:
    """Startup settings from ``VEYVIZ_*``."""
    raw_origins = os.environ.get("VEYVIZ_CORS_ORIGINS", "")
    origins = tuple(part.strip() for part in raw_origins.split(",") if part.strip())
    return AppSettings(
        configure_database=True,
        configure_auth=True,
        migrate_on_start=_flag("VEYVIZ_MIGRATE_ON_START", False),
        run_scheduler=_flag("VEYVIZ_SCHEDULER", True),
        sweep_interval_s=float(
            os.environ.get("VEYVIZ_SWEEP_INTERVAL_S", DEFAULT_SWEEP_INTERVAL_S)
        ),
        cors_origins=origins,
    )


# ----------------------------------------------------------------- the routers


def discover_router_modules() -> Tuple[str, ...]:
    """Every importable module under ``cloud.api`` that exports a ``router``.

    Used by the test that keeps :data:`ROUTER_MODULES` honest. Import errors are
    not swallowed: a module that will not import is a broken deployment, and
    finding that out from a missing endpoint at three in the morning is worse
    than finding it out from a stack trace at build time.
    """
    import cloud.api

    found: List[str] = []
    for entry in sorted(pkgutil.iter_modules(cloud.api.__path__)):
        module = importlib.import_module(f"cloud.api.{entry.name}")
        if isinstance(getattr(module, "router", None), APIRouter):
            found.append(entry.name)
    return tuple(found)


def load_routers(names: Tuple[str, ...] = ROUTER_MODULES) -> List[Tuple[str, APIRouter]]:
    """``(module name, router)`` for each name, in the order given."""
    routers: List[Tuple[str, APIRouter]] = []
    for name in names:
        module = importlib.import_module(f"cloud.api.{name}")
        router = getattr(module, "router", None)
        if not isinstance(router, APIRouter):
            raise RuntimeError(f"cloud.api.{name} exports no APIRouter named 'router'")
        routers.append((name, router))
    return routers


# --------------------------------------------------------------- the scheduler


class Sweeper:
    """The background heartbeat sweep, as an object a test can drive.

    Not a thread and not a cron entry: an asyncio task that awaits its interval
    and runs the (blocking, synchronous) sweep in a worker thread. The sweep
    talks to PostgreSQL through SQLAlchemy's ordinary sync API, so running it on
    the event loop would stall every request in the process for the duration.

    A sweep that raises is logged and the loop continues. The failure this
    guards against is the one that matters: a scheduler that died three weeks ago
    leaves a service that looks healthy, answers requests, and has silently
    stopped keeping the one promise the customer is paying for.
    """

    def __init__(self, *, interval_s: float = DEFAULT_SWEEP_INTERVAL_S) -> None:
        self.interval_s = max(MIN_SWEEP_INTERVAL_S, float(interval_s))
        self.sweeps = 0
        self.failures = 0
        self.last_error: Optional[str] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None:  # pragma: no cover - start is called once
            return
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="veyviz-cloud-sweeper")

    async def stop(self) -> None:
        self._stop.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # pragma: no cover - teardown
            pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
                return  # stop was set: leave without one more sweep
            except asyncio.TimeoutError:
                pass
            await self.sweep_once()

    async def sweep_once(self) -> Dict[Any, Any]:
        """One sweep of every tenant, off the event loop. Never raises."""
        from cloud.api import heartbeat as heartbeat_module

        try:
            results = await asyncio.to_thread(heartbeat_module.sweep_every_tenant)
        except Exception as exc:  # pragma: no cover - a bad sweep must not stop them all
            self.failures += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            _LOG.exception("heartbeat sweep failed")
            return {}
        self.sweeps += 1
        self.last_error = None
        return dict(results)


# ------------------------------------------------------------------ the probes


class Health(BaseModel):
    """``/healthz``: this process is running. Says nothing about the database."""

    status: str = "ok"
    service: str = SERVICE_TITLE
    version: str = SERVICE_VERSION


class Readiness(BaseModel):
    """``/readyz``: this process can reach the database as the application role."""

    status: str
    database: bool
    detail: Optional[str] = None


# ------------------------------------------------------------------ assembly


def create_app(settings: Optional[AppSettings] = None) -> FastAPI:
    """Build the composed application. Import-safe: nothing here does I/O."""
    resolved = settings if settings is not None else app_settings_from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        if resolved.configure_database:
            db_settings = db_module.configure(db_module.settings_from_env())
            _LOG.info("database configured for role %s", db_module.APP_ROLE)
            if resolved.migrate_on_start:
                from cloud.migrations import apply_migrations

                applied = await asyncio.to_thread(
                    apply_migrations, db_settings.platform_url
                )
                _LOG.info(
                    "migrations applied: %s", ", ".join(applied) if applied else "none"
                )
        if resolved.configure_auth:
            from cloud.api.auth import configure_auth
            from cloud.api.auth import settings_from_env as auth_settings_from_env

            configure_auth(auth_settings_from_env())

        sweeper: Optional[Sweeper] = None
        if resolved.run_scheduler:
            sweeper = Sweeper(interval_s=resolved.sweep_interval_s)
            await sweeper.start()
            _LOG.info(
                "heartbeat sweeper running every %.0fs in this process",
                resolved.sweep_interval_s,
            )
        application.state.sweeper = sweeper
        application.state.settings = resolved
        try:
            yield
        finally:
            if sweeper is not None:
                await sweeper.stop()
            if resolved.configure_database:
                db_module.dispose()

    application = FastAPI(
        title=SERVICE_TITLE,
        version=SERVICE_VERSION,
        description=(
            "Multi-tenant cloud for Veyviz installations. Carries identity, "
            "alerts, history, fleet and billing. It is never on the control "
            "path: there is no endpoint here that switches a load, and no "
            "inbound path to a house."
        ),
        lifespan=lifespan,
    )

    if resolved.cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=list(resolved.cors_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    for _name, router in load_routers():
        application.include_router(router)

    @application.get("/healthz", response_model=Health, tags=["operations"])
    def healthz() -> Health:
        """Liveness. Deliberately does not touch PostgreSQL.

        A probe that checked the database would restart every replica when the
        database hiccupped, turning a recoverable blip into a stampede.
        """
        return Health()

    @application.get("/readyz", response_model=Readiness, tags=["operations"])
    def readyz() -> Readiness:
        """Readiness: can this replica actually serve a request?

        One round trip as the application role. It is the app role rather than
        the superuser precisely because that is the login every request uses; a
        probe that passed as ``postgres`` would go green on a deployment whose
        ``veyviz_app`` grants were missing.
        """
        try:
            engine = db_module.get_engine(db_module.DbRole.APP)
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception as exc:
            _LOG.warning("readiness probe failed: %s", exc)
            return Readiness(
                status="unavailable", database=False, detail=type(exc).__name__
            )
        return Readiness(status="ok", database=True)

    return application


#: The ASGI callable. ``uvicorn cloud.app:app``.
app = create_app()


def main() -> int:  # pragma: no cover - exercised by running the container
    """``python3 -m cloud.app``: serve on ``$VEYVIZ_BIND``/``$VEYVIZ_PORT``."""
    import uvicorn

    logging.basicConfig(
        level=os.environ.get("VEYVIZ_LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s %(name)s: %(message)s",
    )
    uvicorn.run(
        "cloud.app:app",
        host=os.environ.get("VEYVIZ_BIND", "0.0.0.0"),
        port=int(os.environ.get("VEYVIZ_PORT", "8080")),
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("VEYVIZ_FORWARDED_ALLOW_IPS", "127.0.0.1"),
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
