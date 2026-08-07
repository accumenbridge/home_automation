-- 001_tenancy.sql -- Tenant -> Account -> Site -> Hub -> Device, users, roles,
-- and the row level security that makes a cross-tenant read impossible rather
-- than merely unlikely.
--
-- HOW ISOLATION WORKS HERE, IN FOUR SENTENCES
-- -------------------------------------------
-- 1. Every tenant-scoped table carries a non-null `tenant_id`.
-- 2. Every such table has ENABLE *and* FORCE ROW LEVEL SECURITY, so the policy
--    applies to the table owner too and not merely to everyone else.
-- 3. Every policy compares `tenant_id` against `veyviz_current_tenant()`, which
--    reads the per-session GUC `veyviz.tenant_id`.
-- 4. The application sets that GUC with `set_config('veyviz.tenant_id', ?, true)`
--    -- the `true` means *transaction-local*, so it reverts at COMMIT or
--    ROLLBACK and a connection cannot go back into the pool still carrying the
--    previous request's tenant.  cloud/db.py is the only place that call is
--    written, and it is written in a `after_begin` hook so it is re-applied for
--    every transaction the session opens rather than once at checkout.
--
-- If the GUC is unset, `veyviz_current_tenant()` returns NULL, `tenant_id = NULL`
-- is NULL, and a NULL policy result is a denial.  No context means no rows.  The
-- failure mode is a blank screen, never somebody else's house.
--
-- WHAT THIS DOES NOT DEFEND AGAINST, SAID OUT LOUD
-- ------------------------------------------------
-- `veyviz_app` can execute `SET veyviz.tenant_id` to any value it likes; nothing
-- in PostgreSQL stops a session from setting its own GUC.  RLS here defends
-- against the failure this phase actually exists to prevent -- a forgotten WHERE
-- clause in one endpoint out of two hundred -- not against an attacker who is
-- already executing arbitrary SQL as the application.  Against that, the tenant
-- id is derived from the authenticated session in exactly one function and
-- nowhere else, and no request parameter is ever passed to it.

SET ROLE veyviz_owner;

-- ---------------------------------------------------------------- enum types

DO $types$
BEGIN
    CREATE TYPE veyviz_role AS ENUM (
        'owner',        -- the customer; full authority over their own account
        'family',       -- household member
        'guest',        -- time-limited by construction; see the CHECK below
        'caretaker',    -- paid help: presence and safety, not billing
        'installer',    -- the integrator's field staff, during commissioning
        'technician',   -- remote support; the WireGuard tunnel identity
        'tenant_admin'  -- the integrator's own staff, across their customers
    );
EXCEPTION WHEN duplicate_object THEN NULL;
END
$types$;

DO $types$
BEGIN
    CREATE TYPE veyviz_scope AS ENUM ('tenant', 'account', 'site', 'hub');
EXCEPTION WHEN duplicate_object THEN NULL;
END
$types$;

-- ------------------------------------------------------------ the primitives

-- The tenant of the current transaction, or NULL if none has been set.
--
-- `current_setting(..., true)` returns NULL for an unset GUC, but a *reset* GUC
-- comes back as the empty string rather than NULL, and ''::uuid is an error, not
-- a NULL.  An error inside a policy is a 500 on every read in the system, so the
-- nullif() is load-bearing and not tidiness.
CREATE OR REPLACE FUNCTION veyviz_current_tenant() RETURNS uuid
LANGUAGE sql
STABLE
AS $$
    SELECT nullif(current_setting('veyviz.tenant_id', true), '')::uuid
$$;

COMMENT ON FUNCTION veyviz_current_tenant() IS
    'Tenant of the current transaction, from the veyviz.tenant_id GUC. NULL when '
    'unset, which every policy treats as a denial.';

-- Is a validity window open right now?  Used by the role_assignments policies,
-- which is how a Guest whose window has closed stops existing as far as the
-- application role is concerned -- no sweeper job, no nightly cron, no
-- `AND valid_until > now()` that somebody forgets to write.
CREATE OR REPLACE FUNCTION veyviz_window_is_open(
    valid_from timestamptz,
    valid_until timestamptz,
    revoked_at timestamptz
) RETURNS boolean
LANGUAGE sql
STABLE
AS $$
    SELECT revoked_at IS NULL
       AND valid_from <= now()
       AND (valid_until IS NULL OR valid_until > now())
$$;

COMMENT ON FUNCTION veyviz_window_is_open(timestamptz, timestamptz, timestamptz) IS
    'True while a grant is in force. now() is the transaction timestamp, so a '
    'long transaction sees one consistent instant.';

-- Turn a table into a tenant-scoped one: RLS on, RLS forced, one policy keyed on
-- the tenant column, and the runtime grants.  Later migrations (events, clips,
-- tunnels, backups, billing) should call this rather than hand-rolling policies,
-- because the failure mode of hand-rolling is a table that looks protected and
-- is not.  cloud/tests/test_tenancy_isolation.py checks *every* table with a
-- tenant_id column, so a future migration that forgets this call fails the suite.
CREATE OR REPLACE FUNCTION veyviz_enable_tenant_rls(
    target regclass,
    tenant_column name DEFAULT 'tenant_id'
) RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    ident text := target::text;
BEGIN
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', ident);
    -- Without FORCE, the owner of the table is exempt and every policy below is
    -- a comment.  This single word is the difference between enforcement and
    -- decoration.
    EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', ident);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %s', ident);
    EXECUTE format(
        'CREATE POLICY tenant_isolation ON %s'
        ' USING (%I = veyviz_current_tenant())'
        ' WITH CHECK (%I = veyviz_current_tenant())',
        ident, tenant_column, tenant_column);
    EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON %s TO veyviz_app, veyviz_admin_app',
        ident);
END
$$;

COMMENT ON FUNCTION veyviz_enable_tenant_rls(regclass, name) IS
    'Enable AND FORCE row level security on a tenant-scoped table and install the '
    'standard tenant_isolation policy. Every new tenant-scoped table must call this.';

-- ------------------------------------------------------------------- tenants

-- The integrator.  Everything else hangs off this row.
CREATE TABLE IF NOT EXISTS tenants (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text NOT NULL,
    is_active   boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- The public storefront of a tenant: what a phone renders on the login screen
-- *before* anybody has authenticated, which is precisely why it cannot live
-- behind the tenant policy.  It is a separate table rather than a set of columns
-- on `tenants` so that "readable without a tenant context" is a property of a
-- whole table that can be reviewed at a glance, instead of a column-level
-- exception hidden in a policy expression.  Nothing about a customer, a site, a
-- hub or a person is permitted in here.
CREATE TABLE IF NOT EXISTS tenant_branding (
    tenant_id       uuid PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    slug            text NOT NULL UNIQUE,
    display_name    text NOT NULL,
    logo_url        text,
    primary_color   text NOT NULL DEFAULT '#1f6feb',
    secondary_color text NOT NULL DEFAULT '#0d1117',
    support_email   text,
    support_phone   text,
    support_url     text,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT tenant_branding_slug_shape
        CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'),
    CONSTRAINT tenant_branding_primary_color_hex
        CHECK (primary_color ~ '^#[0-9a-fA-F]{6}$'),
    CONSTRAINT tenant_branding_secondary_color_hex
        CHECK (secondary_color ~ '^#[0-9a-fA-F]{6}$')
);

-- Every level below carries a composite unique key `(id, tenant_id)` so that its
-- children can hold a composite foreign key back to it *including tenant_id*.
-- That makes "a site whose account belongs to another tenant" unrepresentable
-- rather than merely improbable: PostgreSQL rejects the insert outright, and RLS
-- never has to be the second line of defence for a row that was stitched
-- together wrongly in the first place.

-- ------------------------------------------------------------------ accounts

CREATE TABLE IF NOT EXISTS accounts (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name         text NOT NULL,
    external_ref text,
    is_active    boolean NOT NULL DEFAULT true,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT accounts_tenant_name_key UNIQUE (tenant_id, name),
    CONSTRAINT accounts_id_tenant_key UNIQUE (id, tenant_id)
);
CREATE INDEX IF NOT EXISTS accounts_tenant_idx ON accounts (tenant_id);

-- --------------------------------------------------------------------- sites

CREATE TABLE IF NOT EXISTS sites (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    account_id uuid NOT NULL,
    name       text NOT NULL,
    address    text,
    timezone   text NOT NULL DEFAULT 'Asia/Kolkata',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT sites_account_fkey
        FOREIGN KEY (account_id, tenant_id)
        REFERENCES accounts (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT sites_account_name_key UNIQUE (tenant_id, account_id, name),
    CONSTRAINT sites_id_tenant_key UNIQUE (id, tenant_id)
);
CREATE INDEX IF NOT EXISTS sites_tenant_idx ON sites (tenant_id);
CREATE INDEX IF NOT EXISTS sites_account_idx ON sites (account_id);

-- ---------------------------------------------------------------------- hubs

-- One Home Assistant box in one house.  `agent_token_hash` is a hash and never a
-- token: the contract says no secret in source and no API key in a response
-- body, and a column that holds the real credential is one careless serialiser
-- away from breaking the second half of that.
CREATE TABLE IF NOT EXISTS hubs (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id            uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    site_id              uuid NOT NULL,
    name                 text NOT NULL,
    serial               text NOT NULL,
    hardware_id          text,
    agent_token_hash     text,
    firmware_version     text,
    agent_version        text,
    heartbeat_interval_s integer NOT NULL DEFAULT 300,
    last_seen_at         timestamptz,
    enrolled_at          timestamptz,
    is_active            boolean NOT NULL DEFAULT true,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT hubs_site_fkey
        FOREIGN KEY (site_id, tenant_id)
        REFERENCES sites (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT hubs_tenant_serial_key UNIQUE (tenant_id, serial),
    CONSTRAINT hubs_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT hubs_heartbeat_interval_positive CHECK (heartbeat_interval_s > 0)
);
CREATE INDEX IF NOT EXISTS hubs_tenant_idx ON hubs (tenant_id);
CREATE INDEX IF NOT EXISTS hubs_site_idx ON hubs (site_id);

-- ------------------------------------------------------------------- devices

CREATE TABLE IF NOT EXISTS devices (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    hub_id       uuid NOT NULL,
    node_id      text NOT NULL,
    kind         text NOT NULL,
    name         text NOT NULL,
    is_active    boolean NOT NULL DEFAULT true,
    last_seen_at timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT devices_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT devices_hub_node_key UNIQUE (tenant_id, hub_id, node_id),
    CONSTRAINT devices_id_tenant_key UNIQUE (id, tenant_id)
);
CREATE INDEX IF NOT EXISTS devices_tenant_idx ON devices (tenant_id);
CREATE INDEX IF NOT EXISTS devices_hub_idx ON devices (hub_id);

-- --------------------------------------------------------------------- users

-- A person, inside one tenant.  The same human at two integrators is two rows,
-- deliberately: merging them would create an identity that spans a tenant
-- boundary, and every such identity is a hole in the isolation story.
CREATE TABLE IF NOT EXISTS users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    email         text NOT NULL,
    display_name  text NOT NULL,
    password_hash text,
    phone         text,
    is_active     boolean NOT NULL DEFAULT true,
    last_login_at timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT users_id_tenant_key UNIQUE (id, tenant_id)
);
-- Case-insensitive uniqueness, scoped to the tenant.  Two integrators may each
-- have an owner@example.com and they are not the same person.
CREATE UNIQUE INDEX IF NOT EXISTS users_tenant_email_key
    ON users (tenant_id, lower(email));
CREATE INDEX IF NOT EXISTS users_tenant_idx ON users (tenant_id);

-- ---------------------------------------------------------- role assignments

CREATE TABLE IF NOT EXISTS role_assignments (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id     uuid NOT NULL,
    role        veyviz_role NOT NULL,
    scope_type  veyviz_scope NOT NULL DEFAULT 'tenant',
    scope_id    uuid,
    valid_from  timestamptz NOT NULL DEFAULT now(),
    valid_until timestamptz,
    revoked_at  timestamptz,
    granted_by  uuid,
    note        text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT role_assignments_user_fkey
        FOREIGN KEY (user_id, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT role_assignments_granted_by_fkey
        FOREIGN KEY (granted_by, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE SET NULL (granted_by),
    -- A tenant-wide grant has no scope object; anything narrower must name one.
    CONSTRAINT role_assignments_scope_shape
        CHECK ((scope_type = 'tenant') = (scope_id IS NULL)),
    CONSTRAINT role_assignments_window_ordered
        CHECK (valid_until IS NULL OR valid_until > valid_from),
    -- A guest pass with no closing time is not a guest pass.  The database
    -- refuses to store one, so "we forgot to set an expiry" cannot happen in
    -- any endpoint, script or manual fix-up.
    CONSTRAINT role_assignments_guest_is_time_limited
        CHECK (role <> 'guest' OR valid_until IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS role_assignments_tenant_idx ON role_assignments (tenant_id);
CREATE INDEX IF NOT EXISTS role_assignments_user_idx ON role_assignments (user_id);
CREATE INDEX IF NOT EXISTS role_assignments_scope_idx ON role_assignments (scope_type, scope_id);

-- ================================================================ THE POLICIES

SELECT veyviz_enable_tenant_rls('tenants', 'id');
SELECT veyviz_enable_tenant_rls('accounts');
SELECT veyviz_enable_tenant_rls('sites');
SELECT veyviz_enable_tenant_rls('hubs');
SELECT veyviz_enable_tenant_rls('devices');
SELECT veyviz_enable_tenant_rls('users');

-- Branding: RLS on and forced like everything else, but with a SELECT policy
-- that is deliberately unconditional.  A login screen has to draw an
-- integrator's logo and support number before it knows who is looking, and
-- pretending otherwise would push that lookup into a superuser code path, which
-- is a far worse trade.  Writes stay tenant-scoped.
ALTER TABLE tenant_branding ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_branding FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS branding_is_public ON tenant_branding;
CREATE POLICY branding_is_public ON tenant_branding
    FOR SELECT TO veyviz_app, veyviz_admin_app
    USING (true);

DROP POLICY IF EXISTS branding_write_is_tenant_scoped ON tenant_branding;
CREATE POLICY branding_write_is_tenant_scoped ON tenant_branding
    FOR ALL TO veyviz_app, veyviz_admin_app
    USING (tenant_id = veyviz_current_tenant())
    WITH CHECK (tenant_id = veyviz_current_tenant());

GRANT SELECT, INSERT, UPDATE, DELETE ON tenant_branding TO veyviz_app, veyviz_admin_app;

-- Role assignments: tenant-scoped *and* time-scoped.
--
-- This is where the Guest requirement is met.  There is no sweeper.  An
-- assignment whose window has closed is invisible to `veyviz_app` through the
-- same policy machinery that hides another integrator's rows -- the row is not
-- returned, so no authorisation check can find it, so the guest is denied by the
-- database at the moment the clock passes `valid_until`, transaction by
-- transaction.  A cron job that has not run yet cannot make it otherwise.
ALTER TABLE role_assignments ENABLE ROW LEVEL SECURITY;
ALTER TABLE role_assignments FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS role_assignments_effective ON role_assignments;
CREATE POLICY role_assignments_effective ON role_assignments
    FOR SELECT TO veyviz_app
    USING (
        tenant_id = veyviz_current_tenant()
        AND veyviz_window_is_open(valid_from, valid_until, revoked_at)
    );

-- Issuing a grant is allowed for any window, including one that is already over
-- or has not opened yet -- back-dating an installer's visit and pre-issuing a
-- guest pass for next Tuesday are both real.  What the row cannot do is name
-- another tenant.
DROP POLICY IF EXISTS role_assignments_issue ON role_assignments;
CREATE POLICY role_assignments_issue ON role_assignments
    FOR INSERT TO veyviz_app
    WITH CHECK (tenant_id = veyviz_current_tenant());

-- Amend or revoke, but only while the grant is still in force.  The USING clause
-- is the interesting half: an expired assignment is not visible to UPDATE
-- either, so the application role cannot resurrect a guest by pushing
-- `valid_until` forward after the window shut.  Re-admitting a guest means
-- issuing a new pass, which leaves a row somebody can audit.
DROP POLICY IF EXISTS role_assignments_amend ON role_assignments;
CREATE POLICY role_assignments_amend ON role_assignments
    FOR UPDATE TO veyviz_app
    USING (
        tenant_id = veyviz_current_tenant()
        AND veyviz_window_is_open(valid_from, valid_until, revoked_at)
    )
    -- Not window-open: revoking a grant closes its window, and a WITH CHECK that
    -- demanded an open window would make revocation impossible.
    WITH CHECK (tenant_id = veyviz_current_tenant());

DROP POLICY IF EXISTS role_assignments_withdraw ON role_assignments;
CREATE POLICY role_assignments_withdraw ON role_assignments
    FOR DELETE TO veyviz_app
    USING (
        tenant_id = veyviz_current_tenant()
        AND veyviz_window_is_open(valid_from, valid_until, revoked_at)
    );

-- The tenant-admin console sees its own tenant's history, expired grants
-- included, and nothing outside its tenant.  Separating this by database role
-- rather than by a session flag matters: a flag is something a bug can set, a
-- role is something the connection string decides before any of our code runs.
DROP POLICY IF EXISTS role_assignments_admin ON role_assignments;
CREATE POLICY role_assignments_admin ON role_assignments
    FOR ALL TO veyviz_admin_app
    USING (tenant_id = veyviz_current_tenant())
    WITH CHECK (tenant_id = veyviz_current_tenant());

GRANT SELECT, INSERT, UPDATE, DELETE ON role_assignments TO veyviz_app, veyviz_admin_app;

RESET ROLE;
