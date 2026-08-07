-- 050_events_alerts_heartbeat.sql -- what the hub sends up, what the cloud does
-- with it, and how the cloud notices when a hub stops talking.
--
-- WHY 050 AND NOT 002
-- -------------------
-- Migration numbers are shared state.  Several parts of Phase 4 were written in
-- parallel against the same `cloud/migrations/` directory, and two files that
-- pick the same three digits do not merge badly -- they make `discover()` raise
-- and every test in the suite fail at fixture setup.  This file depends on 001
-- and on nothing else, so it is numbered well clear of the block the other
-- Phase 4 migrations were competing for.  The runner applies by version order,
-- so a later renumbering is a rename and a re-bootstrap, not a rewrite.
--
-- WHAT IS IN HERE
-- ---------------
--   events               one envelope the hub posted, stored once
--   clips                a *reference* to a recording. Never the recording.
--   alerts               something a person has to be told about
--   escalation_steps     who is told, in what order, after how long
--   alert_notifications  the materialised chain for one alert: the evidence
--   hub_monitoring       last time we heard from a hub, and whether we have
--                        already told the customer that we have not
--
-- Every one of them carries `tenant_id` and every one of them ends up in
-- `veyviz_enable_tenant_rls`.  A table here without that call would be a hole in
-- the only property this phase guarantees, and
-- `test_every_tenant_scoped_table_is_protected` walks the catalogue rather than a
-- list, so forgetting the call fails the suite rather than production.
--
-- WHAT IS DELIBERATELY NOT IN HERE
-- --------------------------------
-- No `commands` table.  No `desired_state` column.  No queue of work pointed at
-- a house.  The hub connects outbound only and control does not traverse the
-- cloud, so there is no table here whose rows could be interpreted as an
-- instruction and nothing for an inbound path to drain.  Every table below is
-- either something that already happened or something a *person* must be told.

SET ROLE veyviz_owner;

-- -------------------------------------------------------------------- events
--
-- One row per envelope, and the interesting column is `dedupe_hash`.
--
-- The hub's queue is at-least-once and in order: a batch that was accepted but
-- whose acknowledgement was lost is re-sent, so the receiver has to be the thing
-- that makes delivery exactly-once.  The obvious key is (hub, envelope id) --
-- but a hub whose store is wiped restarts its counter at 1 and would then have
-- every early envelope silently swallowed as a "duplicate" of a record from its
-- previous life.  Adding a hash of the envelope's *content* to the key fixes
-- both directions at once: a genuine re-send has the same id and the same hash
-- and is dropped, while a re-used id carrying different content is a new record
-- and is kept.  `attempts` is excluded from the hash on purpose -- it changes on
-- every retry, and hashing it would turn every retry into a fresh row.
CREATE TABLE IF NOT EXISTS events (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    hub_id       uuid NOT NULL,
    -- The hub's own monotonic id. Not unique on its own: see above.
    envelope_id  bigint NOT NULL,
    kind         text NOT NULL,
    dedupe_hash  text NOT NULL,
    -- When the house produced it, from the hub's injected clock. NULL when the
    -- hub had no clock to read; queries use coalesce(occurred_at, received_at)
    -- rather than inventing a timestamp at write time.
    occurred_at  timestamptz,
    received_at  timestamptz NOT NULL DEFAULT now(),
    payload      jsonb NOT NULL DEFAULT '{}'::jsonb,
    attempts     integer NOT NULL DEFAULT 0,
    CONSTRAINT events_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT events_id_tenant_key UNIQUE (id, tenant_id),
    -- The idempotency key. Named, because the application names it in an
    -- ON CONFLICT clause and an inferred conflict target would silently pick a
    -- different index if one were ever added.
    CONSTRAINT events_idempotency_key
        UNIQUE (tenant_id, hub_id, envelope_id, dedupe_hash),
    CONSTRAINT events_envelope_id_positive CHECK (envelope_id > 0),
    CONSTRAINT events_kind_present CHECK (kind <> ''),
    CONSTRAINT events_attempts_sane CHECK (attempts >= 0)
);
CREATE INDEX IF NOT EXISTS events_tenant_idx ON events (tenant_id);
CREATE INDEX IF NOT EXISTS events_hub_received_idx ON events (hub_id, received_at DESC);
CREATE INDEX IF NOT EXISTS events_kind_idx ON events (tenant_id, kind);

-- --------------------------------------------------------------------- clips
--
-- A clip row is a *reference* -- a key in the integrator's own object storage --
-- and the CHECK below is what keeps it one.  Phase 6's rule is that frames never
-- leave the house; a `storage_ref` holding an inline `data:` URI would be a
-- video sitting in a Postgres row, which is that rule broken by a column type
-- rather than by a decision anybody made.
CREATE TABLE IF NOT EXISTS clips (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    hub_id          uuid NOT NULL,
    -- The event this clip evidences, when there is one. Nullable: a clip may
    -- arrive in a batch before the event it belongs to, and losing the clip
    -- would be worse than losing the link.
    event_id        uuid,
    storage_ref     text NOT NULL,
    storage_backend text NOT NULL DEFAULT 'object-store',
    media_type      text NOT NULL DEFAULT 'video/mp4',
    byte_size       bigint,
    duration_s      numeric(10, 2),
    sha256          text,
    captured_at     timestamptz,
    -- When the integrator's retention policy says this may be deleted. The
    -- cloud holds the reference; whatever prunes the bucket reads this.
    retain_until    timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT clips_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT clips_event_fkey
        FOREIGN KEY (event_id, tenant_id)
        REFERENCES events (id, tenant_id) ON DELETE SET NULL (event_id),
    CONSTRAINT clips_ref_key UNIQUE (tenant_id, hub_id, storage_ref),
    -- A reference, not a payload.
    CONSTRAINT clips_is_a_reference_not_a_recording
        CHECK (storage_ref <> '' AND length(storage_ref) <= 2048
               AND storage_ref !~* '^data:'),
    CONSTRAINT clips_size_sane CHECK (byte_size IS NULL OR byte_size >= 0),
    CONSTRAINT clips_duration_sane CHECK (duration_s IS NULL OR duration_s >= 0)
);
CREATE INDEX IF NOT EXISTS clips_tenant_idx ON clips (tenant_id);
CREATE INDEX IF NOT EXISTS clips_hub_idx ON clips (hub_id, created_at DESC);
CREATE INDEX IF NOT EXISTS clips_event_idx ON clips (event_id);

-- -------------------------------------------------------------------- alerts
--
-- Something a person has to be told.  `dedupe_key` plus the partial unique index
-- below is the alert-storm guard: while an alert is open *or merely
-- acknowledged*, the same condition on the same hub cannot open a second one.
-- A hub that has been down for a week produces one alert, not two thousand --
-- and the customer who acknowledged it is not told again every five minutes,
-- which is how people learn to mute a safety product.
CREATE TABLE IF NOT EXISTS alerts (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    hub_id          uuid NOT NULL,
    event_id        uuid,
    kind            text NOT NULL,
    severity        text NOT NULL DEFAULT 'warning',
    summary         text NOT NULL,
    detail          jsonb NOT NULL DEFAULT '{}'::jsonb,
    status          text NOT NULL DEFAULT 'open',
    dedupe_key      text NOT NULL,
    opened_at       timestamptz NOT NULL DEFAULT now(),
    acknowledged_at timestamptz,
    acknowledged_by uuid,
    resolved_at     timestamptz,
    resolution      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT alerts_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT alerts_event_fkey
        FOREIGN KEY (event_id, tenant_id)
        REFERENCES events (id, tenant_id) ON DELETE SET NULL (event_id),
    CONSTRAINT alerts_acknowledged_by_fkey
        FOREIGN KEY (acknowledged_by, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE SET NULL (acknowledged_by),
    CONSTRAINT alerts_id_tenant_key UNIQUE (id, tenant_id),
    CONSTRAINT alerts_severity_known
        CHECK (severity IN ('info', 'warning', 'safety', 'critical')),
    CONSTRAINT alerts_status_known
        CHECK (status IN ('open', 'acknowledged', 'resolved')),
    -- The status column and the timestamps cannot disagree. An "acknowledged"
    -- alert with no acknowledgement time is a row nobody can audit.
    CONSTRAINT alerts_acknowledged_shape
        CHECK (status <> 'acknowledged' OR acknowledged_at IS NOT NULL),
    CONSTRAINT alerts_resolved_shape
        CHECK ((status = 'resolved') = (resolved_at IS NOT NULL)),
    CONSTRAINT alerts_dedupe_key_present CHECK (dedupe_key <> '')
);
CREATE INDEX IF NOT EXISTS alerts_tenant_idx ON alerts (tenant_id);
CREATE INDEX IF NOT EXISTS alerts_hub_idx ON alerts (hub_id, opened_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS alerts_live_dedupe_key
    ON alerts (tenant_id, hub_id, dedupe_key)
    WHERE status <> 'resolved';

-- --------------------------------------------------------- escalation_steps
--
-- The chain: who is told, in what order, and how long after the alert opened.
-- A step with `after_s = 0` is told immediately; the next is told only if
-- nobody has acknowledged by then, because acknowledging cancels what is still
-- pending.  That is the whole of what "escalation" means here, and it is the
-- reason the delay lives on the step rather than in a config file: it is a
-- promise made per site, to a named person, and it has to be auditable.
--
-- `site_id IS NULL` is the tenant's default chain.  `UNIQUE NULLS NOT
-- DISTINCT` is load-bearing: without it two default chains could each claim
-- position 1, because in SQL two NULLs are not equal and the constraint would
-- not fire.
CREATE TABLE IF NOT EXISTS escalation_steps (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    site_id      uuid,
    position     integer NOT NULL,
    after_s      integer NOT NULL DEFAULT 0,
    channel      text NOT NULL DEFAULT 'push',
    -- A person in this tenant, or a raw address (the integrator's own on-call
    -- number). At least one of the two.
    user_id      uuid,
    contact      text,
    min_severity text NOT NULL DEFAULT 'info',
    -- Does this step reach the CUSTOMER, as opposed to the integrator's own
    -- staff? The heartbeat rule is specifically about telling the customer that
    -- monitoring is down, so "did a customer-facing step fire" has to be a
    -- question the database can answer.
    is_customer  boolean NOT NULL DEFAULT false,
    note         text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT escalation_steps_site_fkey
        FOREIGN KEY (site_id, tenant_id)
        REFERENCES sites (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT escalation_steps_user_fkey
        FOREIGN KEY (user_id, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT escalation_steps_position_key
        UNIQUE NULLS NOT DISTINCT (tenant_id, site_id, position),
    CONSTRAINT escalation_steps_position_positive CHECK (position > 0),
    CONSTRAINT escalation_steps_delay_sane CHECK (after_s >= 0),
    CONSTRAINT escalation_steps_channel_known
        CHECK (channel IN ('push', 'sms', 'voice', 'email', 'webhook')),
    CONSTRAINT escalation_steps_severity_known
        CHECK (min_severity IN ('info', 'warning', 'safety', 'critical')),
    CONSTRAINT escalation_steps_has_a_target
        CHECK (user_id IS NOT NULL OR contact IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS escalation_steps_tenant_idx ON escalation_steps (tenant_id);
CREATE INDEX IF NOT EXISTS escalation_steps_site_idx ON escalation_steps (site_id, position);

-- ------------------------------------------------------ alert_notifications
--
-- The chain, materialised for one alert, at the moment it opened.  Snapshotting
-- the target here rather than joining back to `escalation_steps` at send time is
-- deliberate: this is the record of *who we tried to reach and when*, and it has
-- to keep saying that after somebody edits the chain or leaves the company.
CREATE TABLE IF NOT EXISTS alert_notifications (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    alert_id    uuid NOT NULL,
    position    integer NOT NULL,
    channel     text NOT NULL,
    user_id     uuid,
    contact     text,
    to_customer boolean NOT NULL DEFAULT false,
    due_at      timestamptz NOT NULL,
    state       text NOT NULL DEFAULT 'pending',
    attempts    integer NOT NULL DEFAULT 0,
    sent_at     timestamptz,
    last_error  text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT alert_notifications_alert_fkey
        FOREIGN KEY (alert_id, tenant_id)
        REFERENCES alerts (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT alert_notifications_user_fkey
        FOREIGN KEY (user_id, tenant_id)
        REFERENCES users (id, tenant_id) ON DELETE SET NULL (user_id),
    CONSTRAINT alert_notifications_step_key UNIQUE (tenant_id, alert_id, position),
    CONSTRAINT alert_notifications_state_known
        CHECK (state IN ('pending', 'sent', 'failed', 'cancelled')),
    CONSTRAINT alert_notifications_sent_shape
        CHECK ((state = 'sent') = (sent_at IS NOT NULL)),
    CONSTRAINT alert_notifications_attempts_sane CHECK (attempts >= 0)
);
CREATE INDEX IF NOT EXISTS alert_notifications_tenant_idx ON alert_notifications (tenant_id);
CREATE INDEX IF NOT EXISTS alert_notifications_due_idx
    ON alert_notifications (state, due_at);

-- ------------------------------------------------------------ hub_monitoring
--
-- The cloud half of the assurance promise.  One row per hub: when we last heard
-- from it, how many check-ins it has missed, and -- the column that stops the
-- customer being told the same bad news forty times -- whether we have already
-- raised the alert.
--
-- `last_checkin_at` is the time the cloud *received* something, never the time
-- the house says it produced it.  A hub that has been offline all day and floods
-- its backlog on reconnect posts envelopes stamped this morning; that hub is
-- alive now, and dating its liveness from the payload would leave it looking
-- dead until the backlog caught up.
CREATE TABLE IF NOT EXISTS hub_monitoring (
    hub_id            uuid PRIMARY KEY,
    tenant_id         uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    last_checkin_at   timestamptz,
    -- Specifically an `assurance.heartbeat`, as opposed to any other traffic.
    last_heartbeat_at timestamptz,
    checkins          bigint NOT NULL DEFAULT 0,
    missed_checkins   integer NOT NULL DEFAULT 0,
    -- What the hub said about itself when it last checked in. Recorded, never
    -- trusted as liveness: a hub that says "I am fine" is only telling us it is
    -- running. Both are what a support engineer asks for first -- a hub that is
    -- reachable with a 40,000-envelope queue is a different fault from a hub
    -- that is reachable and whose assurance module has stopped seeing sensors.
    last_queue_depth  integer,
    hub_reported_live boolean,
    monitoring_down   boolean NOT NULL DEFAULT false,
    down_since        timestamptz,
    down_alert_id     uuid,
    last_swept_at     timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT hub_monitoring_hub_fkey
        FOREIGN KEY (hub_id, tenant_id)
        REFERENCES hubs (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT hub_monitoring_alert_fkey
        FOREIGN KEY (down_alert_id, tenant_id)
        REFERENCES alerts (id, tenant_id) ON DELETE SET NULL (down_alert_id),
    CONSTRAINT hub_monitoring_counts_sane
        CHECK (checkins >= 0 AND missed_checkins >= 0),
    CONSTRAINT hub_monitoring_down_shape
        CHECK (monitoring_down = (down_since IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS hub_monitoring_tenant_idx ON hub_monitoring (tenant_id);
CREATE INDEX IF NOT EXISTS hub_monitoring_down_idx
    ON hub_monitoring (tenant_id) WHERE monitoring_down;

-- --------------------------------------------------------------- hub lookup
--
-- Not a new table: the index a hub's own authentication needs.  Every request a
-- hub makes resolves its credential by hashing it and looking the hash up inside
-- the tenant the credential names, and without this that is a scan of every hub
-- the integrator owns, on the hottest path in the service.
CREATE INDEX IF NOT EXISTS hubs_agent_token_hash_idx
    ON hubs (agent_token_hash) WHERE agent_token_hash IS NOT NULL;

-- ================================================================ THE POLICIES
--
-- One call per table, the same call `001_tenancy.sql` makes. Hand-rolling a
-- policy here would produce a table that looks protected and is not; this is the
-- single line that makes a cross-tenant read of somebody's alerts impossible
-- rather than merely unlikely.

SELECT veyviz_enable_tenant_rls('events');
SELECT veyviz_enable_tenant_rls('clips');
SELECT veyviz_enable_tenant_rls('alerts');
SELECT veyviz_enable_tenant_rls('escalation_steps');
SELECT veyviz_enable_tenant_rls('alert_notifications');
SELECT veyviz_enable_tenant_rls('hub_monitoring');

RESET ROLE;
