-- 080_fleet_backup_billing_tunnels.sql -- the operational half of Phase 4:
-- staged OTA, per-hub config backup and its restore, billing, and the WireGuard
-- tunnel registry.
--
-- WHY 080 AND NOT 002
-- -------------------
-- The same reason 050 is not 002.  Migration numbers are shared state and
-- several parts of Phase 4 were written against this directory in parallel; two
-- files claiming the same three digits do not merge badly, they make
-- `discover()` raise and every test in the suite fail at fixture setup.  This
-- file depends on 001 (the tenancy primitives) and on 050 only for `alerts`,
-- which it does not reference, so it is numbered well clear of the block the
-- others were competing for.
--
-- WHAT IS IN HERE
-- ---------------
--   firmware_releases     an artifact the integrator has published
--   rollouts              one staged campaign of one release across one fleet
--   rollout_stages        canary -> early -> fleet, with soak and abort limits
--   rollout_targets       one hub in one rollout, and the version it came from
--   hub_config_backups    one night's config for one hub, content-hashed
--   hub_restores          the record of a config restored onto another box
--   billing_plans         install fee, monthly, per-camera
--   billing_subscriptions one customer on one plan
--   invoices              one period, one customer, issued once
--   invoice_lines         what the invoice is made of
--   tunnel_networks       a WireGuard concentrator
--   tunnel_peers          an enrolled public key: a hub, or a technician
--   tunnel_sessions       who was on the tunnel, to which house, and why
--
-- Every one of them carries `tenant_id` and every one of them gets a policy.
-- `test_every_tenant_scoped_table_is_protected` walks PostgreSQL's catalogue
-- rather than a list, so a table added here without a policy fails the suite
-- rather than production.
--
-- WHAT IS DELIBERATELY NOT IN HERE
-- --------------------------------
-- Nothing that names an entity, a load or a state.  A rollout target names an
-- *artifact version* and nothing else; there is no column anywhere below whose
-- value a hub could interpret as "switch this".  Control does not traverse the
-- cloud, and the schema is the cheapest place to make that structural rather
-- than a rule somebody has to remember.
--
-- The tunnel deserves the same sentence said out loud, because "remote access"
-- is where this rule usually dies.  Nothing here opens a port in a house.  A hub
-- peer dials *out* to the concentrator and holds the tunnel from its side; a
-- technician dials out to the same concentrator; the two meet in the middle.
-- The rows below are public keys and grants -- there is no column that can hold
-- a private key, and `test_the_tunnel_registry_holds_no_private_keys` enumerates
-- the columns so a later one cannot be added quietly.

SET ROLE veyviz_owner;

-- =========================================================== FLEET: artifacts
--
-- A release is a *reference* to an image in the integrator's own storage, for
-- the same reason a clip is: the bytes belong in a bucket and a firmware image
-- inside a Postgres row is a decision nobody made on purpose.  `sha256` is not
-- decoration -- it is what a hub checks before it flashes itself, and a rollout
-- whose artifact cannot be verified is a fleet-wide brick waiting for a bad CDN
-- day.
CREATE TABLE IF NOT EXISTS firmware_releases (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    -- 'device-firmware' is an ESP32 image; 'hub-image' is the box in the house.
    artifact_kind text NOT NULL DEFAULT 'device-firmware',
    -- Which thing it is for: 'utility-node', 'presence-node', 'veyviz-hub'.
    component     text NOT NULL,
    version       text NOT NULL,
    storage_ref   text NOT NULL,
    sha256        text NOT NULL,
    byte_size     bigint,
    notes         text,
    published_at  timestamptz NOT NULL DEFAULT now(),
    is_active     boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT firmware_releases_version_key
        UNIQUE (tenant_id, artifact_kind, component, version),
    CONSTRAINT firmware_releases_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT firmware_releases_kind_known
        CHECK (artifact_kind IN ('device-firmware', 'hub-image')),
    -- A reference, not a payload.  Same rule as clips, same reason.
    CONSTRAINT firmware_releases_is_a_reference
        CHECK (storage_ref <> '' AND length(storage_ref) <= 2048
               AND storage_ref !~* '^data:'),
    CONSTRAINT firmware_releases_digest_shape CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT firmware_releases_version_present CHECK (version <> ''),
    CONSTRAINT firmware_releases_size_sane CHECK (byte_size IS NULL OR byte_size >= 0)
);
CREATE INDEX IF NOT EXISTS firmware_releases_tenant_idx ON firmware_releases (tenant_id);

-- ============================================================ FLEET: rollouts
--
-- Staged, per tenant.  "Staged" is the whole safety property: an image goes to
-- three houses, then thirty, then the fleet, and each gate is a soak time plus a
-- failure budget.  A rollout that could go everywhere at once is a rollout that
-- can brick an integrator's entire book of business in four minutes, and the
-- fix for that is a truck per house.
CREATE TABLE IF NOT EXISTS rollouts (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    release_id          uuid NOT NULL,
    name                text NOT NULL,
    status              text NOT NULL DEFAULT 'planned',
    -- Why it stopped, when it stopped for a reason rather than by finishing.
    halted_reason       text,
    created_by          uuid,
    created_at          timestamptz NOT NULL DEFAULT now(),
    started_at          timestamptz,
    completed_at        timestamptz,
    rolled_back_at      timestamptz,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT rollouts_release_fkey
        FOREIGN KEY (release_id, tenant_id)
        REFERENCES firmware_releases (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT rollouts_created_by_fkey
        FOREIGN KEY (created_by, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE SET NULL (created_by),
    CONSTRAINT rollouts_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT rollouts_name_key UNIQUE (tenant_id, name),
    CONSTRAINT rollouts_status_known
        CHECK (status IN ('planned', 'in_progress', 'paused', 'completed', 'rolled_back')),
    CONSTRAINT rollouts_rollback_shape
        CHECK ((status = 'rolled_back') = (rolled_back_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS rollouts_tenant_idx ON rollouts (tenant_id);

-- One rung of the ladder.  `min_soak_s` is measured from the moment the previous
-- stage closed: a canary that succeeded thirty seconds ago has not proved that
-- the image survives a night, and most firmware faults that matter are the ones
-- that appear on the second boot or after eight hours of uptime.
--
-- `max_failures` is a budget, not a ratio, because a ratio on a three-house
-- canary rounds to "one failure is 33% and 33% is under the 50% threshold".
CREATE TABLE IF NOT EXISTS rollout_stages (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    rollout_id   uuid NOT NULL,
    position     integer NOT NULL,
    name         text NOT NULL,
    min_soak_s   integer NOT NULL DEFAULT 0,
    max_failures integer NOT NULL DEFAULT 0,
    status       text NOT NULL DEFAULT 'pending',
    opened_at    timestamptz,
    closed_at    timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT rollout_stages_rollout_fkey
        FOREIGN KEY (rollout_id, tenant_id)
        REFERENCES rollouts (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT rollout_stages_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT rollout_stages_position_key UNIQUE (tenant_id, rollout_id, position),
    CONSTRAINT rollout_stages_position_positive CHECK (position > 0),
    CONSTRAINT rollout_stages_soak_sane CHECK (min_soak_s >= 0),
    CONSTRAINT rollout_stages_budget_sane CHECK (max_failures >= 0),
    CONSTRAINT rollout_stages_status_known
        CHECK (status IN ('pending', 'open', 'closed', 'aborted'))
);
CREATE INDEX IF NOT EXISTS rollout_stages_tenant_idx ON rollout_stages (tenant_id);
CREATE INDEX IF NOT EXISTS rollout_stages_rollout_idx ON rollout_stages (rollout_id, position);

-- One hub, in one stage, of one rollout.
--
-- `from_release_id` is the column the rollback story rests on.  It is recorded
-- when the hub is enrolled into the rollout, *before* anything is offered, so
-- "put it back the way it was" is a fact in the database rather than an
-- inference from a log.  A hub whose previous version has no release row (it
-- shipped from the factory that way) can still be enrolled -- `from_version`
-- keeps the string -- but it cannot be rolled back to an artifact nobody has,
-- and the code says so out loud rather than offering an image that does not
-- exist.
CREATE TABLE IF NOT EXISTS rollout_targets (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    rollout_id      uuid NOT NULL,
    stage_id        uuid NOT NULL,
    hub_id          uuid NOT NULL,
    release_id      uuid NOT NULL,
    from_release_id uuid,
    from_version    text,
    state           text NOT NULL DEFAULT 'pending',
    attempts        integer NOT NULL DEFAULT 0,
    offered_at      timestamptz,
    started_at      timestamptz,
    completed_at    timestamptz,
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT rollout_targets_rollout_fkey
        FOREIGN KEY (rollout_id, tenant_id)
        REFERENCES rollouts (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT rollout_targets_stage_fkey
        FOREIGN KEY (stage_id, tenant_id)
        REFERENCES rollout_stages (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT rollout_targets_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT rollout_targets_release_fkey
        FOREIGN KEY (release_id, tenant_id)
        REFERENCES firmware_releases (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT rollout_targets_from_release_fkey
        FOREIGN KEY (from_release_id, tenant_id)
        REFERENCES firmware_releases (id, tenant_id) ON DELETE SET NULL (from_release_id),
    -- One hub is in a rollout once.  Enrolling it twice would mean two rows
    -- disagreeing about which version it came from, and the rollback would pick
    -- whichever the planner happened to read first.
    CONSTRAINT rollout_targets_hub_key UNIQUE (tenant_id, rollout_id, hub_id),
    CONSTRAINT rollout_targets_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT rollout_targets_state_known
        CHECK (state IN ('pending', 'offered', 'installing', 'succeeded',
                         'failed', 'rolled_back', 'skipped')),
    CONSTRAINT rollout_targets_attempts_sane CHECK (attempts >= 0)
);
CREATE INDEX IF NOT EXISTS rollout_targets_tenant_idx ON rollout_targets (tenant_id);
CREATE INDEX IF NOT EXISTS rollout_targets_hub_idx ON rollout_targets (hub_id, state);
CREATE INDEX IF NOT EXISTS rollout_targets_stage_idx ON rollout_targets (stage_id, state);

-- ============================================================ BACKUP: config
--
-- One night, one hub, one config document.
--
-- `config` is jsonb rather than a blob because a restore has to be *readable*:
-- the installer standing in the hallway with a replacement box needs to be told
-- which secrets they must re-enter, and that answer comes from walking the
-- document.  `content_sha256` is over the stored (already redacted) document, so
-- two identical nights are recognisable as such and a restore can prove it wrote
-- what it read.
--
-- Nothing secret is stored here.  `cloud/api/backup.py` redacts every key whose
-- name looks like a credential before the row is written and leaves a marker
-- behind, so the restore can say "this hub needs its WiFi password again"
-- instead of silently restoring a house onto a network it cannot join.
CREATE TABLE IF NOT EXISTS hub_config_backups (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id            uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    hub_id               uuid NOT NULL,
    taken_at             timestamptz NOT NULL DEFAULT now(),
    source               text NOT NULL DEFAULT 'nightly',
    schema_version       integer NOT NULL DEFAULT 1,
    -- Snapshotted from the hub row at backup time.  A restore onto a replacement
    -- box happens *because* the original is gone, and joining back to a row that
    -- may have been deactivated in the meantime is how a restore discovers, at
    -- the worst possible moment, that it cannot name what it is restoring.
    hub_serial           text NOT NULL,
    hub_name             text NOT NULL,
    site_id              uuid NOT NULL,
    firmware_version     text,
    agent_version        text,
    heartbeat_interval_s integer NOT NULL DEFAULT 300,
    device_count         integer NOT NULL DEFAULT 0,
    config               jsonb NOT NULL DEFAULT '{}'::jsonb,
    content_sha256       text NOT NULL,
    byte_size            integer NOT NULL DEFAULT 0,
    -- True when this night's document hashed the same as the previous one. Lets
    -- pruning keep every *change* and shed the repeats without re-reading blobs.
    unchanged            boolean NOT NULL DEFAULT false,
    redacted_paths       jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT hub_config_backups_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT hub_config_backups_site_fkey
        FOREIGN KEY (site_id, tenant_id)
        REFERENCES sites (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT hub_config_backups_id_tenant_key UNIQUE (id, tenant_id),
    -- The nightly job runs once a night; re-running it for the same instant is a
    -- retry, not a second backup.
    CONSTRAINT hub_config_backups_taken_key UNIQUE (tenant_id, hub_id, taken_at),
    CONSTRAINT hub_config_backups_digest_shape
        CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT hub_config_backups_config_is_an_object
        CHECK (jsonb_typeof(config) = 'object'),
    CONSTRAINT hub_config_backups_redacted_is_an_array
        CHECK (jsonb_typeof(redacted_paths) = 'array'),
    CONSTRAINT hub_config_backups_source_known
        CHECK (source IN ('nightly', 'manual', 'pre-rollout', 'pre-restore')),
    CONSTRAINT hub_config_backups_counts_sane
        CHECK (device_count >= 0 AND byte_size >= 0 AND heartbeat_interval_s > 0)
);
CREATE INDEX IF NOT EXISTS hub_config_backups_tenant_idx ON hub_config_backups (tenant_id);
CREATE INDEX IF NOT EXISTS hub_config_backups_hub_idx
    ON hub_config_backups (hub_id, taken_at DESC);

-- The record of a restore.  Kept because "which config is this box running, and
-- where did it come from" is the first question asked when a replaced hub
-- behaves oddly, and the second is "who did it and when".
CREATE TABLE IF NOT EXISTS hub_restores (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    backup_id           uuid NOT NULL,
    source_hub_id       uuid NOT NULL,
    target_hub_id       uuid NOT NULL,
    restored_at         timestamptz NOT NULL DEFAULT now(),
    restored_by         uuid,
    devices_restored    integer NOT NULL DEFAULT 0,
    config_sha256       text NOT NULL,
    credential_reissued boolean NOT NULL DEFAULT false,
    -- Names of the settings the installer must type back in by hand, because
    -- they were redacted on the way into the backup and were never stored.
    secrets_to_reenter  jsonb NOT NULL DEFAULT '[]'::jsonb,
    note                text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT hub_restores_backup_fkey
        FOREIGN KEY (backup_id, tenant_id)
        REFERENCES hub_config_backups (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT hub_restores_source_fkey
        FOREIGN KEY (source_hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT hub_restores_target_fkey
        FOREIGN KEY (target_hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT hub_restores_by_fkey
        FOREIGN KEY (restored_by, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE SET NULL (restored_by),
    CONSTRAINT hub_restores_digest_shape CHECK (config_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT hub_restores_counts_sane CHECK (devices_restored >= 0),
    CONSTRAINT hub_restores_secrets_is_an_array
        CHECK (jsonb_typeof(secrets_to_reenter) = 'array')
);
CREATE INDEX IF NOT EXISTS hub_restores_tenant_idx ON hub_restores (tenant_id);
CREATE INDEX IF NOT EXISTS hub_restores_target_idx ON hub_restores (target_hub_id, restored_at DESC);

-- =================================================================== BILLING
--
-- MONEY IS AN INTEGER NUMBER OF MINOR UNITS.  Never a float, never `numeric`
-- that somebody will eventually divide.  An invoice that is off by one paisa is
-- an invoice an accountant will not sign, and floating point makes that happen
-- for free at a rate of about one line in a few thousand.  Every amount below is
-- `bigint` and every division in `cloud/api/billing.py` is integer division with
-- an explicit rounding rule.
CREATE TABLE IF NOT EXISTS billing_plans (
    id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id                uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    code                     text NOT NULL,
    name                     text NOT NULL,
    currency                 text NOT NULL DEFAULT 'INR',
    install_fee_minor        bigint NOT NULL DEFAULT 0,
    monthly_minor            bigint NOT NULL DEFAULT 0,
    -- Zero on a home plan.  The per-camera charge is a Business-tier line and
    -- the schema lets a plan simply not have one, so "a household was billed
    -- per camera" is impossible rather than merely unlikely.
    per_camera_monthly_minor bigint NOT NULL DEFAULT 0,
    included_cameras         integer NOT NULL DEFAULT 0,
    is_active                boolean NOT NULL DEFAULT true,
    created_at               timestamptz NOT NULL DEFAULT now(),
    updated_at               timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT billing_plans_code_key UNIQUE (tenant_id, code),
    CONSTRAINT billing_plans_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT billing_plans_code_shape CHECK (code ~ '^[a-z0-9][a-z0-9_-]{0,62}$'),
    CONSTRAINT billing_plans_currency_shape CHECK (currency ~ '^[A-Z]{3}$'),
    CONSTRAINT billing_plans_amounts_sane
        CHECK (install_fee_minor >= 0 AND monthly_minor >= 0
               AND per_camera_monthly_minor >= 0 AND included_cameras >= 0)
);
CREATE INDEX IF NOT EXISTS billing_plans_tenant_idx ON billing_plans (tenant_id);

CREATE TABLE IF NOT EXISTS billing_subscriptions (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id            uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    account_id           uuid NOT NULL,
    plan_id              uuid NOT NULL,
    started_on           date NOT NULL,
    ended_on             date,
    -- Capped at 28 so that "the 30th" does not silently mean "the 1st" in
    -- February and produce two invoices in one month for half the fleet.
    billing_day          integer NOT NULL DEFAULT 1,
    -- Set the moment the install fee appears on an invoice, in the same
    -- transaction.  It is the reason a biller re-run cannot charge it twice.
    install_fee_invoiced boolean NOT NULL DEFAULT false,
    -- An agreed camera count that overrides the live inventory. NULL means
    -- "count what is actually installed", which is the honest default.
    camera_count_override integer,
    note                 text,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT billing_subscriptions_account_fkey
        FOREIGN KEY (account_id, tenant_id)
        REFERENCES accounts (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT billing_subscriptions_plan_fkey
        FOREIGN KEY (plan_id, tenant_id)
        REFERENCES billing_plans (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT billing_subscriptions_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT billing_subscriptions_window_ordered
        CHECK (ended_on IS NULL OR ended_on >= started_on),
    CONSTRAINT billing_subscriptions_billing_day_sane
        CHECK (billing_day BETWEEN 1 AND 28),
    CONSTRAINT billing_subscriptions_cameras_sane
        CHECK (camera_count_override IS NULL OR camera_count_override >= 0)
);
CREATE INDEX IF NOT EXISTS billing_subscriptions_tenant_idx ON billing_subscriptions (tenant_id);
-- One live subscription per customer.  Two would each issue an invoice every
-- month and the customer would be charged twice for the same house.
CREATE UNIQUE INDEX IF NOT EXISTS billing_subscriptions_one_live_per_account
    ON billing_subscriptions (tenant_id, account_id) WHERE ended_on IS NULL;

CREATE TABLE IF NOT EXISTS invoices (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    account_id      uuid NOT NULL,
    subscription_id uuid NOT NULL,
    period_start    date NOT NULL,
    period_end      date NOT NULL,
    issued_on       date NOT NULL,
    currency        text NOT NULL DEFAULT 'INR',
    total_minor     bigint NOT NULL DEFAULT 0,
    status          text NOT NULL DEFAULT 'issued',
    paid_at         timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT invoices_account_fkey
        FOREIGN KEY (account_id, tenant_id)
        REFERENCES accounts (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT invoices_subscription_fkey
        FOREIGN KEY (subscription_id, tenant_id)
        REFERENCES billing_subscriptions (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT invoices_id_tenant_key UNIQUE (id, tenant_id),
    -- The idempotency key.  A biller that runs twice -- a cron that overlapped,
    -- an operator who re-ran it after a timeout -- produces one invoice.
    CONSTRAINT invoices_period_key UNIQUE (tenant_id, subscription_id, period_start),
    CONSTRAINT invoices_period_ordered CHECK (period_end > period_start),
    CONSTRAINT invoices_status_known
        CHECK (status IN ('draft', 'issued', 'paid', 'void')),
    CONSTRAINT invoices_paid_shape CHECK ((status = 'paid') = (paid_at IS NOT NULL)),
    CONSTRAINT invoices_currency_shape CHECK (currency ~ '^[A-Z]{3}$'),
    CONSTRAINT invoices_total_sane CHECK (total_minor >= 0)
);
CREATE INDEX IF NOT EXISTS invoices_tenant_idx ON invoices (tenant_id);
CREATE INDEX IF NOT EXISTS invoices_account_idx ON invoices (account_id, period_start DESC);

CREATE TABLE IF NOT EXISTS invoice_lines (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    invoice_id   uuid NOT NULL,
    position     integer NOT NULL,
    kind         text NOT NULL,
    description  text NOT NULL,
    -- Fractional for a pro-rated first month: "17 of 31 days" is 0.5484, and
    -- rounding it to 1 would overcharge every mid-month install in the fleet.
    quantity     numeric(12, 4) NOT NULL DEFAULT 1,
    unit_minor   bigint NOT NULL DEFAULT 0,
    amount_minor bigint NOT NULL DEFAULT 0,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT invoice_lines_invoice_fkey
        FOREIGN KEY (invoice_id, tenant_id)
        REFERENCES invoices (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT invoice_lines_position_key UNIQUE (tenant_id, invoice_id, position),
    CONSTRAINT invoice_lines_position_positive CHECK (position > 0),
    CONSTRAINT invoice_lines_kind_known
        CHECK (kind IN ('install', 'monthly', 'per_camera', 'credit')),
    CONSTRAINT invoice_lines_quantity_sane CHECK (quantity >= 0)
);
CREATE INDEX IF NOT EXISTS invoice_lines_tenant_idx ON invoice_lines (tenant_id);
CREATE INDEX IF NOT EXISTS invoice_lines_invoice_idx ON invoice_lines (invoice_id, position);

-- =================================================================== TUNNELS
--
-- The concentrator.  Its own key is a *public* key -- that is what a WireGuard
-- peer publishes -- and its endpoint is a hostname and a port that anybody may
-- learn.  Neither is a secret and neither is a way in: a peer still has to be
-- enrolled and inside its window to be in the generated configuration.
--
-- `config_serial` is bumped on every change to the peer set.  A concentrator
-- polls it and re-reads when it moves, which is how a revocation reaches the
-- data plane in seconds rather than at the next scheduled push.
CREATE TABLE IF NOT EXISTS tunnel_networks (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name          text NOT NULL,
    endpoint_host text NOT NULL,
    endpoint_port integer NOT NULL DEFAULT 51820,
    public_key    text NOT NULL,
    address_range text NOT NULL,
    config_serial bigint NOT NULL DEFAULT 1,
    is_active     boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT tunnel_networks_name_key UNIQUE (tenant_id, name),
    CONSTRAINT tunnel_networks_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT tunnel_networks_port_sane CHECK (endpoint_port BETWEEN 1 AND 65535),
    -- 32 bytes, base64. Not a proof of anything, but it catches the paste that
    -- put a private key, a fingerprint or an SSH key in this column.
    CONSTRAINT tunnel_networks_key_shape
        CHECK (public_key ~ '^[A-Za-z0-9+/]{43}=$'),
    CONSTRAINT tunnel_networks_serial_sane CHECK (config_serial > 0)
);
CREATE INDEX IF NOT EXISTS tunnel_networks_tenant_idx ON tunnel_networks (tenant_id);

-- An enrolled peer: a hub that dials out and holds the tunnel, or a technician
-- who dials in to the concentrator to reach it.
--
-- THE COLUMNS THAT DO NOT EXIST HERE ARE THE POINT.  There is no
-- `private_key`, no `preshared_key`, no `config` blob.  The private half of a
-- WireGuard identity is generated on the machine that will use it and never
-- travels; this table holds the public half and the grant.  A registry that
-- stored private keys would be a single row whose leak opens every house an
-- integrator owns.
--
-- `valid_from` / `valid_until` / `revoked_at` are named to match
-- `role_assignments` exactly, so the same `veyviz_window_is_open()` applies and
-- the same policy shape works.  That is not tidiness: it means a revoked
-- technician stops existing to `veyviz_app` at the instant `revoked_at` is set,
-- in whichever transaction asks next, with no sweeper, no renewal cycle and no
-- config push in between.
CREATE TABLE IF NOT EXISTS tunnel_peers (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id         uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    network_id        uuid NOT NULL,
    peer_kind         text NOT NULL,
    hub_id            uuid,
    user_id           uuid,
    label             text NOT NULL,
    public_key        text NOT NULL,
    assigned_ip       inet NOT NULL,
    valid_from        timestamptz NOT NULL DEFAULT now(),
    valid_until       timestamptz,
    revoked_at        timestamptz,
    revoked_by        uuid,
    revocation_reason text,
    last_handshake_at timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT tunnel_peers_network_fkey
        FOREIGN KEY (network_id, tenant_id)
        REFERENCES tunnel_networks (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT tunnel_peers_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT tunnel_peers_user_fkey
        FOREIGN KEY (user_id, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT tunnel_peers_revoked_by_fkey
        FOREIGN KEY (revoked_by, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE SET NULL (revoked_by),
    CONSTRAINT tunnel_peers_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT tunnel_peers_key_key UNIQUE (tenant_id, network_id, public_key),
    CONSTRAINT tunnel_peers_ip_key UNIQUE (tenant_id, network_id, assigned_ip),
    CONSTRAINT tunnel_peers_kind_known CHECK (peer_kind IN ('hub', 'technician')),
    CONSTRAINT tunnel_peers_hub_shape CHECK ((peer_kind = 'hub') = (hub_id IS NOT NULL)),
    CONSTRAINT tunnel_peers_technician_shape
        CHECK ((peer_kind = 'technician') = (user_id IS NOT NULL)),
    -- A technician credential with no expiry is a key on a keyring for ever.
    -- The same shape as `role_assignments_guest_is_time_limited`, and for the
    -- same reason: "we forgot the expiry" must not be a bug anybody can write.
    CONSTRAINT tunnel_peers_technician_is_time_limited
        CHECK (peer_kind <> 'technician' OR valid_until IS NOT NULL),
    CONSTRAINT tunnel_peers_window_ordered
        CHECK (valid_until IS NULL OR valid_until > valid_from),
    CONSTRAINT tunnel_peers_key_shape
        CHECK (public_key ~ '^[A-Za-z0-9+/]{43}=$')
);
CREATE INDEX IF NOT EXISTS tunnel_peers_tenant_idx ON tunnel_peers (tenant_id);
CREATE INDEX IF NOT EXISTS tunnel_peers_network_idx ON tunnel_peers (network_id, peer_kind);
CREATE INDEX IF NOT EXISTS tunnel_peers_user_idx ON tunnel_peers (user_id);

-- Who was on the tunnel, to which house, when, and why.  A support session into
-- somebody's home is an event a customer is entitled to see afterwards, so it is
-- a row rather than a log line -- and the row survives the peer being revoked,
-- which is exactly when somebody wants to read it.
CREATE TABLE IF NOT EXISTS tunnel_sessions (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    peer_id    uuid NOT NULL,
    hub_id     uuid NOT NULL,
    user_id    uuid,
    opened_at  timestamptz NOT NULL DEFAULT now(),
    closed_at  timestamptz,
    reason     text NOT NULL,
    ticket_ref text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT tunnel_sessions_peer_fkey
        FOREIGN KEY (peer_id, tenant_id)
        REFERENCES tunnel_peers (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT tunnel_sessions_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT tunnel_sessions_user_fkey
        FOREIGN KEY (user_id, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE SET NULL (user_id),
    CONSTRAINT tunnel_sessions_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT tunnel_sessions_window_ordered
        CHECK (closed_at IS NULL OR closed_at >= opened_at),
    CONSTRAINT tunnel_sessions_reason_present CHECK (reason <> '')
);
CREATE INDEX IF NOT EXISTS tunnel_sessions_tenant_idx ON tunnel_sessions (tenant_id);
CREATE INDEX IF NOT EXISTS tunnel_sessions_hub_idx ON tunnel_sessions (hub_id, opened_at DESC);
CREATE INDEX IF NOT EXISTS tunnel_sessions_open_idx
    ON tunnel_sessions (tenant_id) WHERE closed_at IS NULL;

-- ================================================================ THE POLICIES
--
-- One call per table, the same call 001 and 050 make.  Hand-rolling a policy
-- produces a table that looks protected and is not, so everything that wants the
-- ordinary rule gets the ordinary rule and only `tunnel_peers` is written out --
-- because it needs the time window as well, and that is worth reading.

SELECT veyviz_enable_tenant_rls('firmware_releases');
SELECT veyviz_enable_tenant_rls('rollouts');
SELECT veyviz_enable_tenant_rls('rollout_stages');
SELECT veyviz_enable_tenant_rls('rollout_targets');
SELECT veyviz_enable_tenant_rls('hub_config_backups');
SELECT veyviz_enable_tenant_rls('hub_restores');
SELECT veyviz_enable_tenant_rls('billing_plans');
SELECT veyviz_enable_tenant_rls('billing_subscriptions');
SELECT veyviz_enable_tenant_rls('invoices');
SELECT veyviz_enable_tenant_rls('invoice_lines');
SELECT veyviz_enable_tenant_rls('tunnel_networks');
SELECT veyviz_enable_tenant_rls('tunnel_sessions');

-- Tunnel peers: tenant-scoped *and* time-scoped, exactly like role_assignments.
--
-- This is where "revoking a technician takes effect immediately" is actually
-- met.  There is no renewal cycle and no config-push job in the path: a peer
-- whose window has closed is not a row `veyviz_app` can see, so every
-- authorisation query and every generated concentrator configuration excludes it
-- from the instant `revoked_at` is written -- in whichever transaction asks
-- next, whether or not anything ran overnight.
ALTER TABLE tunnel_peers ENABLE ROW LEVEL SECURITY;
ALTER TABLE tunnel_peers FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS tunnel_peers_effective ON tunnel_peers;
CREATE POLICY tunnel_peers_effective ON tunnel_peers
    FOR SELECT TO veyviz_app
    USING (
        tenant_id = veyviz_current_tenant()
        AND veyviz_window_is_open(valid_from, valid_until, revoked_at)
    );

-- Enrolling for any window, including one that opens next Tuesday: a technician
-- flying out on Thursday gets their credential issued on Monday.  What the row
-- cannot do is name another tenant.
DROP POLICY IF EXISTS tunnel_peers_enrol ON tunnel_peers;
CREATE POLICY tunnel_peers_enrol ON tunnel_peers
    FOR INSERT TO veyviz_app
    WITH CHECK (tenant_id = veyviz_current_tenant());

-- Amend while in force.  As with role_assignments, the USING clause is the
-- interesting half: a revoked peer is invisible to UPDATE too, so the app role
-- cannot un-revoke a credential by pushing `valid_until` forward.  Re-admitting
-- a technician means enrolling a new key, which leaves a row somebody can audit.
DROP POLICY IF EXISTS tunnel_peers_amend ON tunnel_peers;
CREATE POLICY tunnel_peers_amend ON tunnel_peers
    FOR UPDATE TO veyviz_app
    USING (
        tenant_id = veyviz_current_tenant()
        AND veyviz_window_is_open(valid_from, valid_until, revoked_at)
    )
    WITH CHECK (tenant_id = veyviz_current_tenant());

DROP POLICY IF EXISTS tunnel_peers_withdraw ON tunnel_peers;
CREATE POLICY tunnel_peers_withdraw ON tunnel_peers
    FOR DELETE TO veyviz_app
    USING (
        tenant_id = veyviz_current_tenant()
        AND veyviz_window_is_open(valid_from, valid_until, revoked_at)
    );

-- The console: its own tenant's whole history, revoked peers included, and
-- nothing outside its tenant.  It is also the connection revocation is written
-- on -- PostgreSQL checks an updated row against the SELECT policies too, so a
-- role that cannot see a revoked peer cannot be the one that revokes it.  See
-- the long comment on `tenant_admin_session` in cloud/api/auth.py.
DROP POLICY IF EXISTS tunnel_peers_admin ON tunnel_peers;
CREATE POLICY tunnel_peers_admin ON tunnel_peers
    FOR ALL TO veyviz_admin_app
    USING (tenant_id = veyviz_current_tenant())
    WITH CHECK (tenant_id = veyviz_current_tenant());

GRANT SELECT, INSERT, UPDATE, DELETE ON tunnel_peers TO veyviz_app, veyviz_admin_app;

RESET ROLE;
