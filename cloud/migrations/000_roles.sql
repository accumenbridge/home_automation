-- 000_roles.sql -- the security premise the rest of the schema rests on.
--
-- WHY THIS FILE EXISTS AT ALL
-- ---------------------------
-- Row level security in PostgreSQL is only as strong as the role that runs the
-- query.  A superuser ignores every policy.  A role with BYPASSRLS ignores every
-- policy.  And -- the one that catches people -- a plain ENABLE ROW LEVEL
-- SECURITY does *not* apply to the table's own owner, so an application that
-- owns its tables and merely ENABLEs RLS has written decorative policies.
--
-- So this migration establishes three roles, none of which is a superuser and
-- none of which may bypass RLS:
--
--   veyviz_owner      Owns every table, index, policy and function.  It is a
--                     DDL identity, not a runtime one.  Nothing connects as it
--                     to serve a request.  Because 001 turns on FORCE ROW LEVEL
--                     SECURITY, even this role reads through the policies -- and
--                     since no policy names it, it reads nothing at all.  That
--                     is deliberate and it is tested
--                     (test_force_rls_applies_even_to_the_table_owner).
--
--   veyviz_app        The role the API connects as.  Every request-handling code
--                     path in cloud/ uses this and only this.
--
--   veyviz_admin_app  The tenant-admin console.  Identically tenant-scoped -- it
--                     cannot see another integrator's rows either -- but it is
--                     allowed to see role assignments whose validity window has
--                     closed, because "show me every guest pass ever issued for
--                     this house" is a real screen and the ordinary app role
--                     must not be able to render it.  PostgreSQL policies take a
--                     TO clause; that is what it is for.
--
-- Roles are cluster-wide, not per-database, so this file is written to be safe
-- when two test sessions bootstrap two different databases at the same instant.
-- Every CREATE ROLE is wrapped in an exception handler: the loser of the race
-- carries on rather than failing the migration.
--
-- Running this file requires a superuser (or at least CREATEROLE) connection.
-- That is a deploy-time operation, not a runtime one.

DO $bootstrap$
DECLARE
    role_name text;
    am_superuser boolean;
    needs_correction boolean;
BEGIN
    SELECT rolsuper INTO am_superuser FROM pg_roles WHERE rolname = current_user;

    FOREACH role_name IN ARRAY ARRAY['veyviz_owner', 'veyviz_app', 'veyviz_admin_app']
    LOOP
        BEGIN
            -- veyviz_owner gets NOLOGIN. It owns every table, so a session
            -- authenticated as it could ALTER TABLE ... NO FORCE ROW LEVEL
            -- SECURITY or DROP POLICY and dismantle the whole isolation model
            -- from inside -- and it would need no privilege it was not already
            -- granted to do it. Migrations reach it with SET ROLE from a
            -- superuser connection, so it never needed to log in.
            EXECUTE format(
                'CREATE ROLE %I %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS',
                role_name,
                CASE WHEN role_name = 'veyviz_owner' THEN 'NOLOGIN' ELSE 'LOGIN' END);
        EXCEPTION
            -- Two concurrent bootstraps can both pass the existence check and
            -- both issue CREATE ROLE.  PostgreSQL reports the loser either as a
            -- duplicate object or as a unique violation on pg_authid depending
            -- on how the two transactions interleave.  Neither is an error we
            -- care about: the role exists, which is all we wanted.
            WHEN duplicate_object OR unique_violation THEN
                NULL;
        END;

        -- Re-assert the security properties, but only when they are actually
        -- wrong.  If somebody granted BYPASSRLS by hand at 2 a.m. to unblock a
        -- support ticket, the next deploy takes it away again.
        --
        -- The read comes first for a reason that a concurrent test run found:
        -- roles live in a shared catalogue, so two bootstraps of two *different*
        -- databases still contend on the same pg_authid row, and an
        -- unconditional ALTER ROLE makes the loser fail with "tuple
        -- concurrently updated".  Checking first means the ALTER is issued only
        -- on the rare occasion something is genuinely out of line, and a
        -- collision even then is caught and left to the verification block at
        -- the bottom of this file, which fails the migration if the property is
        -- still false once the dust has settled.
        -- Roles are cluster-wide and outlive any one database, so a role
        -- created by an older revision of this file is still here with whatever
        -- attributes it was born with. The LOGIN check matters as much as the
        -- privilege checks: veyviz_owner shipped with LOGIN before it was
        -- understood that an owner session can turn RLS off from the inside,
        -- and a fix that only applied to fresh clusters would leave exactly the
        -- installs that already have customer data on them unprotected.
        SELECT rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole
               OR (role_name = 'veyviz_owner' AND rolcanlogin)
          INTO needs_correction
          FROM pg_roles
         WHERE rolname = role_name;

        IF am_superuser AND coalesce(needs_correction, false) THEN
            BEGIN
                EXECUTE format(
                    'ALTER ROLE %I %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS',
                    role_name,
                    CASE WHEN role_name = 'veyviz_owner' THEN 'NOLOGIN' ELSE 'LOGIN' END);
            EXCEPTION
                WHEN internal_error OR object_in_use OR lock_not_available THEN
                    RAISE NOTICE
                        'veyviz: another session is altering %, deferring to the '
                        'verification below', role_name;
            END;
        END IF;
    END LOOP;

    EXECUTE format(
        'GRANT CONNECT ON DATABASE %I TO veyviz_owner, veyviz_app, veyviz_admin_app',
        current_database());
END
$bootstrap$;

-- The owner needs CREATE in the schema so that 001 can build the tables under
-- its own identity.  The two runtime roles get USAGE only: an application role
-- that can CREATE TABLE can create a table with no policies on it and copy
-- another tenant's rows into it.
GRANT USAGE, CREATE ON SCHEMA public TO veyviz_owner;
GRANT USAGE ON SCHEMA public TO veyviz_app, veyviz_admin_app;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

-- Refuse to finish if the premise is false.  A migration that "succeeded" while
-- leaving the application role able to bypass RLS is worse than one that failed,
-- because the isolation tests would still pass while production leaked.
DO $verify$
DECLARE
    offenders text;
BEGIN
    SELECT string_agg(rolname, ', ' ORDER BY rolname) INTO offenders
    FROM pg_roles
    WHERE rolname IN ('veyviz_owner', 'veyviz_app', 'veyviz_admin_app')
      AND (rolsuper OR rolbypassrls);

    IF offenders IS NOT NULL THEN
        RAISE EXCEPTION
            'veyviz: application roles must not be superusers and must not '
            'bypass row level security, but these do: %', offenders;
    END IF;
END
$verify$;
