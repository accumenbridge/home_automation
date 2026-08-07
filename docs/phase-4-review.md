# Veyviz Phase 4 review — the multi-tenant cloud

**What this document is.** An account of what the Phase 4 cloud actually does, written
after it was built, against the files that exist. It is not the plan. Where the plan and
the result differ, the result is recorded and the difference is named — including one
item from the contract's scope list that was **not built**, in §7.

**Scope.** Everything under `cloud/`, and the changes to `Makefile`,
`.github/workflows/ci.yml`, `docker-compose.yml` and `tools/check_no_wallclock.py` that
put it inside the gates the rest of the repository already runs.

**Date of record:** 2026-08-07. PostgreSQL 16, Python 3.11, FastAPI 0.141, SQLAlchemy 2.0.

---

## 1. What Phase 4 delivers

11,374 lines of Python across 18 modules, 1,565 lines of SQL in four migrations, and
**237 tests** — every one of which runs against a real PostgreSQL cluster with real
row-level security. There is no SQLite fallback anywhere in `cloud/tests`, and §2
explains why that is a design decision rather than an omission.

| Module | What it is | Surface |
|---|---|---|
| `cloud/db.py` | Engines, sessions, and **the one place a tenant context is ever set**. Three roles, one database. | — |
| `cloud/migrations/` | `000_roles`, `001_tenancy`, `050_events_alerts_heartbeat`, `080_fleet_backup_billing_tunnels`, plus an Alembic-style runner with a checksum ledger. | CLI |
| `cloud/models/` | SQLAlchemy models for the tenancy hierarchy. Deliberately thin: the security story is in the SQL. | — |
| `cloud/api/auth.py` | PBKDF2 passwords, signed session tokens, seven roles, six capabilities, four scope levels. | `/v1/auth/*` |
| `cloud/api/tenants.py` | People and grants inside one integrator. | `/v1/tenant/*` |
| `cloud/api/branding.py` | Per-tenant name, logo, colours, support contact — served to the login screen **before** anyone has authenticated. | `/v1/branding/*` |
| `cloud/api/ingest.py` | The hub's way in. Envelope batches, idempotent by envelope id. | `/v1/ingest`, `/v1/clips` |
| `cloud/api/heartbeat.py` | Check-ins, and the sweep that notices silence. | `/v1/heartbeat`, `/v1/monitoring` |
| `cloud/api/alerts.py` | Alerts, deduplication, and the escalation chain with retries. | `/v1/alerts/*` |
| `cloud/api/fleet.py` | Firmware and hub-image releases, staged per-tenant rollouts with soak times and rollback. | `/v1/fleet/*` |
| `cloud/api/backup.py` | Nightly per-hub config backup, and the restore. | `/v1/backups/*` |
| `cloud/api/billing.py` | Install fee, monthly recurring, per-camera for Business. Idempotent biller. | `/v1/billing/*` |
| `cloud/api/tunnels.py` | WireGuard registry with per-technician revocable credentials. | `/v1/tunnels/*` |
| `cloud/app.py` | The composed application. `uvicorn cloud.app:app`. | `/healthz`, `/readyz` |

**44 paths, 55 operations.** 51 of them refuse an anonymous caller with a 401; the four
that do not are `POST /v1/auth/login`, `GET /v1/branding/{slug}` (a login screen must
know whose logo to draw before anybody has logged in) and the two probes.
`cloud/tests/test_app.py::test_every_non_public_route_refuses_an_anonymous_caller` walks
all 51 on every run.

**Tests, by file:**

```
test_tenancy_isolation.py  31    test_ingest.py    22    test_backup.py    17
test_auth.py               29    test_app.py       20    test_billing.py   17
test_fleet.py              22    test_tunnels.py   19    test_branding.py  17
test_alerts.py             17    test_heartbeat.py 15    test_db.py        11
                                                                     total 237
```

---

## 2. The isolation model, in plain terms

### The claim

**A query that would return another integrator's rows returns nothing, and it is
PostgreSQL that decides so — not the application.** If every `WHERE tenant_id = ...` in
this codebase were deleted tomorrow, the answers would not change.

### How it works, in four sentences

Every tenant-scoped table carries a `tenant_id` column and a policy that reads
`tenant_id = veyviz_current_tenant()`. That function is one line:

```sql
SELECT nullif(current_setting('veyviz.tenant_id', true), '')::uuid
```

Before any statement runs, the request's transaction sets that variable to the tenant of
the *authenticated principal*, and to nothing else — never from a path parameter, a query
string or a header the client controls. Requests connect as `veyviz_app`, which is not a
superuser and is not the owner of the tables, so the policies bind it.

### Why the details are the whole of it

**Transaction-local, not session-level.** The setting is applied with
`set_config('veyviz.tenant_id', $1, true)` — the `true` is `is_local`. PostgreSQL itself
reverts it at `COMMIT` or `ROLLBACK`. This matters because connections are pooled: a
session-level `SET` would ride a pooled connection into the *next* request, which would
then read and write as the previous tenant while every line of its code said otherwise.
There is no cleanup here that a stray `return` can skip, because the cleanup *is* the
transaction ending, and a transaction always ends.

**Re-applied per transaction.** The binding is installed from a SQLAlchemy `after_begin`
hook rather than once at the top of the request, so code that commits half way through
and keeps working is still inside its tenant on the next statement rather than silently
seeing nothing.

**Scrubbed at check-in anyway.** A pool listener issues `RESET ALL` when a connection goes
back. Redundant on the happy path, and that is the point: it is the layer that catches the
connection some future code path sets a session-level value on.

**`FORCE`, not just `ENABLE`.** All 27 tenant tables are `ENABLE` *and* `FORCE ROW LEVEL
SECURITY`. Without `FORCE`, the table owner is exempt — and the owner is a role that
exists in every deployment. `test_force_rls_applies_even_to_the_table_owner` connects as
`veyviz_owner` and proves it.

**No tenant means no rows, not all rows.** `veyviz_current_tenant()` returns `NULL` when
the variable is unset, and `tenant_id = NULL` is never true. A bug that forgot to set the
context produces an empty page, which somebody investigates — not a full one, which
nobody does.

**Writes too.** Every policy carries `WITH CHECK`, not only `USING`. Reading someone
else's rows is the leak everyone thinks of; *writing* a row stamped with someone else's
`tenant_id` is the one that corrupts two integrators at once — a rollout row planted in
another tenant would put an image on their fleet.

### Expiry is part of the same mechanism

A Guest pass is not enforced by a cron job that might not have run, and not by an `if` in
a handler. `role_assignments` and `tunnel_peers` have five policies each, and the read,
update and delete policies all carry:

```sql
veyviz_window_is_open(valid_from, valid_until, revoked_at)
--   revoked_at IS NULL AND valid_from <= now() AND (valid_until IS NULL OR valid_until > now())
```

`now()` there is the *transaction* timestamp inside PostgreSQL. When a Guest's window
closes, the row stops being visible to `veyviz_app` at that instant, with no job to run
and nothing to deploy. The same shape revokes a technician's WireGuard credential.

Two consequences worth stating because they are easy to get wrong:

- The **update** policy also requires the window to be open, so an expired grant cannot be
  resurrected by pushing `valid_until` forward. `test_an_expired_guest_cannot_be_resurrected_by_an_update`.
- The `veyviz_admin_app` role *can* see closed windows, because an integrator's console
  has to be able to show "this guest's access ended on Tuesday". It is still tenant-scoped;
  the extra visibility is over time, never over tenants.

### The hierarchy

`Tenant (integrator) → Account (customer) → Site → Hub → Device`. Roles are granted at a
scope: `tenant`, `account`, `site` or `hub`. Seven roles — Owner, Family, Guest,
Caretaker, Installer, Technician, TenantAdmin — resolve to six capabilities. A child row
cannot point at a parent in another tenant; that is a foreign key plus the policy on the
parent, and `test_a_child_cannot_point_at_another_tenants_parent` covers it.

### The three database logins

| Role | Used by | Isolation |
|---|---|---|
| `veyviz_app` | every request-handling path | full RLS, expiry windows enforced |
| `veyviz_admin_app` | the integrator's own console | full RLS; may additionally read grants whose window has closed |
| superuser | `platform_session()` — provisioning a new integrator, and nothing else | **bypasses RLS** |

`platform_session()` is deliberately verbose to type and deliberately easy to grep for.
No request handler calls it. The one scheduled job that does — `sweep_every_tenant`, which
by definition asks a question about all tenants — uses it for a single statement that
selects nothing but tenant ids, then does every piece of real work inside an ordinary
per-tenant session.

### Why the tests use raw SQL

`cloud/tests/conftest.py` offers three ways to reach the database, and the isolation tests
use the third: a bare `psycopg` connection as a named role, with no ORM, no model and no
query builder anywhere in the path. A test that went through the application's own query
layer could be made to pass by the application's own filtering, and would then be testing
the wrong layer. This is the property the licensing story rests on, so the test is written
so that it would still pass with every `.filter()` in the service deleted.

---

## 3. The contract's named tests, and what each actually proves

| Test | Where | What it does |
|---|---|---|
| `test_cross_tenant_access_denied` | `test_tenancy_isolation.py:71` | Connects as `veyviz_app` with tenant A's context, selects tenant B's rows by primary key through raw SQL, asserts zero — and separately asserts, through the superuser, that those rows exist. Without the second half, "zero rows" would be indistinguishable from an empty schema. |
| `test_rls_survives_missing_application_filter` | `:143` | The same with no predicate at all: `SELECT * FROM accounts` as the app role, and only one tenant's rows come back. |
| `test_expired_guest_is_denied_by_the_database` | `:193` | A guest whose `valid_until` has passed. The row is invisible to `veyviz_app` and visible to the superuser, so the denial is demonstrably the policy and not a missing row. |
| `test_heartbeat_miss_two_notifies_customer` | `test_heartbeat.py:159` | One missed check-in raises nothing. Two raises a `critical` alert and the escalation chain delivers it **to the customer**, not only to the integrator. |
| `test_backup_restores_to_a_replacement_hub` | `test_backup.py:195` | Takes a backup of hub A, restores it onto a *different* hub row, and checks the config landed. An untested backup is not a backup. |
| `test_no_endpoint_can_actuate_a_load` | `test_fleet.py:873` | Imports every module in `cloud.api` by walking the package — not from a list — and refuses any route path, handler name or response field spelled like a command. |

`cloud/tests/test_app.py` adds the same actuation walk over the *assembled* routing table
and over every schema in the OpenAPI document, which is a slightly different set: a module
could export a clean router and the application could mount something else.

The structural half of the no-actuation argument is in the migrations, and it is the
stronger half: there is no `commands` table, no `desired_state` column and no queue
pointed at a house, so there is nothing for an inbound path to drain even if somebody
built one. `hub/veyviz_agent/cloud.py` has no receive side at all — it checks a status
code and discards the body — and its own test reads that module's AST to prove it.

---

## 4. Other verified behaviour

- **Monitoring silence is the alert.** Liveness is *reception* time, never payload time.
  A hub that was offline all day and floods its backlog on reconnect is alive now; dating
  its liveness from the payload would leave it looking dead until the backlog drained, and
  would raise a monitoring-down alert about a house that is talking to us at that moment.
- **Recovery is announced.** The same people who were told monitoring was down are told it
  is back. Anything less leaves a customer believing their house is unwatched.
- **Escalation is not defeated by a failed gateway.** A delivery is retried, then marked
  failed, and the *next* step keeps its own due time — from the customer's side "the
  gateway was down" and "nobody picked up" are the same event.
- **Two dispatchers do not double-send.** `dispatch_due` takes its rows `FOR UPDATE SKIP
  LOCKED`, so two machines split the work.
- **The biller is idempotent and catches up**, bounded by `MAX_CATCHUP_PERIODS` so a
  service that was down for a year produces a loud partial result rather than twelve
  unreviewed invoices.
- **No secret in a response body, and no private key in the database at all.** A hub
  credential is stored as a hash and handed over exactly once, at provisioning. The tunnel
  registry has no `private_key` column and no `preshared_key` column — it holds public
  keys, allowed IPs and a validity window, and nothing else;
  `test_the_tunnel_registry_holds_no_private_keys` enumerates the columns so a future
  migration cannot quietly add one.
- **A Guest's token dies with their pass.** `_token_horizon` cuts the token back to the end
  of the last grant window, so a pass closing at 18:00 does not mint a credential that is
  syntactically valid until midnight. That is a convenience, not the enforcement — even a
  token that outlived its grants would be useless, because authority is re-derived per
  request and an expired grant is invisible to the read.
- **The signing key is never a constant.** A missing `VEYVIZ_SESSION_SECRET` produces a
  random per-process key **and a warning**, not a default. Tokens then die with the
  process, which is inconvenient and safe; a constant in source would be convenient and
  would let anyone holding the repository mint an Owner.

---

## 5. How Phase 4 is wired into the gates

A phase that is not in the gates rots. Four changes, and each one is a thing that now
fails a build.

**`make test-cloud`, and `make test` includes it.** Preceded by `make pg-ready`, which
fails with one actionable line if no cluster is reachable rather than with forty
connection errors. It fails rather than skips: a suite that quietly skipped the isolation
tests and printed "ok" would retire the reviewer's attention while proving nothing.

**`make coverage-cloud`, and `make coverage` includes it.** Floor of 85% overall, with
`cloud/db.py` and `cloud/app.py` gated *individually* at the same figure — a package
average would let the module that sets the tenant context rot behind twenty others.
Currently: **92.4% total, `db.py` 99.1%, `app.py` 96.6%**.

**A `cloud` job in CI, with its own PostgreSQL.** Its own job because it is the only one
in the workflow that needs a server, and folding a database into the simulation job would
make the cheapest and most-read answer in CI depend on the most expensive infrastructure
in it. The job stands up `postgres:16` with trust auth, applies the migrations to a fresh
cluster, **proves the checksum ledger still refuses an edited migration** by tampering with
one and expecting failure, runs the suite, re-runs the six named tests with `-v` so a
reviewer can see them by name, and builds the container image. The `coverage` job gets the
same cluster.

**`tools/check_no_wallclock.py` now covers `cloud/` — under a different rule.** This is
the change most worth reading, because the obvious version of it would have been wrong.
The simulator's ban exists so a fifty-six-day scenario runs in a second; the hub's exists
so a four-week baseline is testable. Neither argument applies to a service whose job
includes knowing what time it actually is, and banning `datetime.now()` here would have
been cargo-culting a rule into a tree where it means nothing. So the cloud gets its own
profile, aimed at the three ways a real-time service gets time and randomness wrong:

- **Naive datetimes.** `datetime.now()` *with no argument*, `datetime.utcnow()` and
  `date.today()` are refused; `datetime.now(timezone.utc)` is fine. Every timestamp column
  here is `timestamptz`, so a naive value is either a `TypeError` or — much worse — a
  silent reinterpretation in the server's local zone. The row deciding whether a Guest's
  window is still open is compared against one of these.
- **`time.sleep()`.** A request handler that sleeps is a worker serving nobody.
- **Anything from `random`.** Refused outright, *including a seeded `Random`* — which the
  simulator's profile explicitly allows, and which is exactly the defect here. This service
  mints hub credentials, WireGuard keys and session tokens; `random` is a Mersenne Twister
  whose state is recoverable from a few hundred outputs. `secrets` is the module for
  material an attacker must not guess.

CI self-tests the profile **in both directions**, and the second direction is the one that
matters: a check that only ever rejects would pass just as happily if it rejected
everything. So CI writes a file with a naive `now`, a seeded `Random` and a `sleep` and
fails if the linter accepts it — then writes a file with an aware `now` and `secrets` and
fails if the linter *rejects* it.

There is exactly one `# noqa: wallclock` in `cloud/`: the migration runner's retry backoff,
which is a deploy-time CLI waiting for a concurrent bootstrap that has no event to await.
It carries a comment saying so.

**`docker compose up` brings the stack up.** `postgres` → `cloud-migrate` (runs to
completion) → `cloud` on :8080. Migrations are a *service* rather than a
`MIGRATE_ON_START=1` flag, and that is deliberate: with more than one replica,
migrate-on-boot is every replica racing through the same DDL. The runner survives that race
— it holds an advisory lock — but surviving is not being designed for. Schema changes are a
deploy step, and the topology says so. The simulator moved to `profiles: [checks]`, because
`up` should start the thing you want running and a stack whose `up` blocks on a five-minute
test run is a stack nobody uses.

---

## 6. Deliberately deferred

These were considered and left out, with the reason.

- **Refresh tokens and revocation lists.** Sessions are twelve hours (shorter for a
  Guest, capped at their window), and the way to end one early today is to revoke the
  grant — which the database enforces on the next transaction. A refresh-token rotation
  scheme without a revocation store is worse than a short-lived token; with one it is a
  second piece of state to keep consistent. Not until there is a reason.
- **A per-tenant rate limiter.** Belongs at the edge with the TLS terminator, where it can
  see an IP before a request costs a database connection. Putting it in the application
  would be visible, testable and in the wrong place.
- **Read replicas / connection multiplexing.** The RLS design is compatible with both —
  the tenant context is transaction-local, which is exactly what pgbouncer in transaction
  mode requires — but neither is worth the operational surface at zero installs.
- **An outbox for notifications.** Deliveries are recorded in `alert_notifications` and
  retried by the sweep, which gives at-least-once with a bounded retry. A general outbox
  with a separate relay is the right answer at a volume this service does not have.
- **Soft deletes / audit trail of every mutation.** Grants carry `revoked_at` and alerts
  carry their full lifecycle, because those are the two things somebody will be asked
  about. A generic audit log across 27 tables is a schema decision to make once there is a
  compliance requirement naming what it must contain.
- **The `app` and `edge-vision` trees.** Phases 5 and 6. Not touched here.

---

## 7. Not delivered — the LLM proxy

The Phase 4 contract's scope list ends with *"LLM proxy so API keys never live on hubs."*
**It was not built.** There is no `cloud/api/llm.py`, no route under `/v1/llm`, and no
table holding provider credentials.

This is recorded as a gap rather than as a deferral, because it is the one scope item with
a security argument behind it: `hub/veyviz_agent/llm.py` exists on the other side, and
until this endpoint is written, any site wanting language features has to hold a provider
key on a box in somebody's utility room. What it needs when it is built:

- a per-tenant provider credential, encrypted at rest with a key that is not in the
  database (see §8) and never returned in a response body;
- per-tenant and per-hub budget accounting, because the failure mode of a proxy without a
  budget is one customer's runaway loop billed to the integrator;
- the same authentication as `/v1/ingest` — a hub credential, not a user session;
- and it must remain outbound-only in shape: a request in, a completion out, and nothing
  in the response that a hub is expected to *act* on, or it becomes the control path this
  phase spent 237 tests refusing to be.

---

## 8. What needs a real deployment, not code

Everything below is correct in the code and unproven until it runs somewhere real. No test
in this repository can settle any of it.

1. **A notification gateway.** The default `Notifier` is `LoggingNotifier`, which writes
   the delivery to the log with the recipient in it and reports success. That is
   deliberate — a service not yet wired up fails *visibly* rather than silently dropping
   the one notification the customer was promised — but a deployment that ships without
   calling `set_default_notifier()` has an escalation chain that escalates into a log file.
   This is the single highest-consequence item on this list.
2. **TLS, and a terminator in front.** The service speaks plain HTTP and honours
   `X-Forwarded-*` only from `VEYVIZ_FORWARDED_ALLOW_IPS` (default `127.0.0.1`). Set that
   to the actual proxy, or a client can spoof its own source address.
3. **`VEYVIZ_SESSION_SECRET`, from a secret manager.** Without it every restart
   invalidates every session. With it in an environment variable in a compose file, it is
   in your shell history and your backups.
4. **Database credentials and TLS to PostgreSQL.** The compose stack uses trust auth on an
   isolated network, matching the development cluster. That is not a deployment.
5. **One scheduler, not N.** `VEYVIZ_SCHEDULER=1` runs the heartbeat sweep in-process.
   With multiple replicas this is *safe* — `open_alert` deduplicates on `dedupe_key` and
   `dispatch_due` uses `SKIP LOCKED` — but it is N sweeps a minute against one database.
   Set `VEYVIZ_SCHEDULER=0` on the web replicas and run exactly one worker with it on. Then
   watch that worker: a scheduler that died three weeks ago leaves a service that answers
   requests, looks healthy, and has silently stopped keeping the promise it exists for.
   `Sweeper.sweeps` and `Sweeper.failures` are there to be scraped.
6. **Clip storage.** `clips` holds a `storage_ref`, and the object store behind it — bucket,
   lifecycle policy, signed-URL expiry, and the retention period the customer was actually
   promised — is a deployment decision this repository does not make.
7. **WireGuard, really.** The registry stores peers, public keys, allowed IPs and the
   revocation window. It does not run a WireGuard server. Revoking a peer in this database
   removes it from the generated configuration; **the running interface must then be
   reconfigured**, or a revoked technician keeps a live tunnel until the next reload. Wire
   that reload to revocation, and prove it, before selling technician access.
8. **Payments.** The biller produces invoices and totals. It does not take money, and no
   payment processor is integrated. Tax is not modelled.
9. **Backup of the cloud's own database.** §1 delivers per-hub config backup and a tested
   restore. The cluster holding all of it has no backup policy here. PITR, an off-site
   copy, and a *restore rehearsal* — because the argument in `test_backup_restores_to_a_
   replacement_hub` applies with more force one level up.
10. **Migrations against real data volume.** Every migration here has only ever run on an
    empty database. `ALTER TABLE` on a table with fifty million events is a different
    operation, and the ledger will not tell you that.
11. **Clock discipline on the hosts.** Guest expiry, session expiry and heartbeat windows
    are all `now()` on the database server. NTP is load-bearing.
12. **The compose stack itself has been validated but not run.** `docker compose config`
    passes and the image's layout was verified by reproducing it on disk (the tree at
    `/app/cloud`, `WORKDIR /app`, `python3 -m cloud.app` serving `/readyz` against real
    PostgreSQL). No Docker daemon was available in the environment this phase was built
    in, so `docker compose up` itself is unrun. CI builds the image on every push, which
    is where that gap closes.

---

## 9. Reading the enforcement yourself

```bash
make pg-ready        # is there a cluster to talk to
make test-cloud      # 237 tests, real PostgreSQL, real RLS
make coverage-cloud  # with db.py and app.py gated individually
make lint            # includes the cloud wall-clock profile
make cloud-db        # create the database and apply every migration
make cloud-run       # serve on :8080
docker compose up    # postgres, migrations, the API
```

The isolation claim is three files: `cloud/migrations/001_tenancy.sql` for the policies,
`cloud/db.py` for where the tenant context is set, and
`cloud/tests/test_tenancy_isolation.py` for the proof. They are meant to be read in that
order, and the argument in each of their module docstrings is the reason for the code
under it.
