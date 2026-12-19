-- Roles. None of them is a superuser and none has BYPASSRLS.
--
--   milaan_owner     owns the schema and tables. Cannot log in. FORCE ROW LEVEL SECURITY applies to it too.
--   milaan_app       group role that every tenant policy is written for. Cannot log in.
--   milaan_api       login role for the web API      (member of milaan_app)
--   milaan_worker    login role for the run worker   (member of milaan_app)
--   milaan_auth      owns login_lookup(), the only code that may read users before a tenant is known
--   milaan_dispatch  owns claim_run(), the only code that may see the run queue across tenants
--
-- Login passwords are set by `milaan migrate` from the environment, never in this file.
DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['milaan_owner', 'milaan_app', 'milaan_auth', 'milaan_dispatch'] LOOP
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN', r);
        END IF;
    END LOOP;
    FOREACH r IN ARRAY ARRAY['milaan_api', 'milaan_worker'] LOOP
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('CREATE ROLE %I LOGIN', r);
        END IF;
    END LOOP;
    -- The migrating user need not be a superuser (it is not one on RDS or Cloud SQL); CREATEROLE is
    -- enough as long as it can SET ROLE to the roles it has just made.
    FOREACH r IN ARRAY ARRAY['milaan_owner', 'milaan_auth', 'milaan_dispatch'] LOOP
        EXECUTE format('GRANT %I TO %I', r, current_user);
    END LOOP;
END $$;

GRANT milaan_app TO milaan_api, milaan_worker;

CREATE SCHEMA milaan AUTHORIZATION milaan_owner;

SET ROLE milaan_owner;
SET search_path = milaan;

GRANT USAGE ON SCHEMA milaan TO milaan_app, milaan_auth, milaan_dispatch;

-- Tenant context -----------------------------------------------------------------------------------
-- Set with set_config(..., is_local => true), so it ends with the transaction and cannot leak through a
-- connection pool. When it is missing these return NULL, every policy compares against NULL, and the
-- answer is zero rows.

CREATE FUNCTION app_firm_id() RETURNS uuid LANGUAGE sql STABLE
    RETURN nullif(current_setting('app.firm_id', true), '')::uuid;

CREATE FUNCTION app_user_id() RETURNS uuid LANGUAGE sql STABLE
    RETURN nullif(current_setting('app.user_id', true), '')::uuid;

-- Tables -------------------------------------------------------------------------------------------
-- Two rules hold everywhere, and tests/test_schema.py checks them against the catalog:
--   * Foreign keys between tenant tables include firm_id. Postgres does not apply RLS to foreign key
--     checks, so a plain REFERENCES clients(id) would let one firm attach rows to another firm's client.
--   * Unique constraints include firm_id. Otherwise a "duplicate key" error tells one firm what another has.

CREATE TABLE firms (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code        text NOT NULL UNIQUE CHECK (code ~ '^[a-z0-9-]{3,40}$'),
    name        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id        uuid NOT NULL REFERENCES firms (id),
    email          text NOT NULL CHECK (email = lower(email)),
    name           text NOT NULL,
    role           text NOT NULL CHECK (role IN ('partner', 'staff')),
    password_hash  text NOT NULL,
    active         boolean NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (firm_id, email),
    UNIQUE (firm_id, id)
);

CREATE TABLE clients (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id     uuid NOT NULL REFERENCES firms (id),
    name        text NOT NULL,
    gstin       text NOT NULL CHECK (length(gstin) = 15),
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (firm_id, gstin),
    UNIQUE (firm_id, id)
);

CREATE TABLE client_staff (
    firm_id    uuid NOT NULL,
    client_id  uuid NOT NULL,
    user_id    uuid NOT NULL,
    PRIMARY KEY (firm_id, client_id, user_id),
    FOREIGN KEY (firm_id, client_id) REFERENCES clients (firm_id, id),
    FOREIGN KEY (firm_id, user_id) REFERENCES users (firm_id, id)
);
CREATE INDEX ON client_staff (firm_id, user_id);

CREATE TABLE uploads (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id      uuid NOT NULL,
    client_id    uuid NOT NULL,
    source       text NOT NULL CHECK (source IN ('books', 'portal')),
    period       text NOT NULL CHECK (period ~ '^\d{4}-(0[1-9]|1[0-2])$'),
    filename     text NOT NULL,
    sha256       text NOT NULL,
    doc_count    integer NOT NULL,
    warnings     jsonb NOT NULL DEFAULT '[]',
    uploaded_by  uuid NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (firm_id, client_id, source, period),
    UNIQUE (firm_id, client_id, id),
    FOREIGN KEY (firm_id, client_id) REFERENCES clients (firm_id, id),
    FOREIGN KEY (firm_id, uploaded_by) REFERENCES users (firm_id, id)
);

-- One row per invoice, credit note or debit note, from either side.
CREATE TABLE documents (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    firm_id         uuid NOT NULL,
    client_id       uuid NOT NULL,
    upload_id       uuid NOT NULL,
    source          text NOT NULL CHECK (source IN ('books', 'portal')),
    period          text NOT NULL,
    gstin           text NOT NULL,
    supplier        text NOT NULL,
    doc_type        text NOT NULL CHECK (doc_type IN ('INV', 'CN', 'DN')),
    number          text NOT NULL,
    date            date NOT NULL,
    taxable         numeric(16, 2) NOT NULL,
    igst            numeric(16, 2) NOT NULL,
    cgst            numeric(16, 2) NOT NULL,
    sgst            numeric(16, 2) NOT NULL,
    cess            numeric(16, 2) NOT NULL,
    itc_available   boolean NOT NULL DEFAULT true,
    itc_reason      text NOT NULL DEFAULT '',
    reverse_charge  boolean NOT NULL DEFAULT false,
    FOREIGN KEY (firm_id, client_id, upload_id) REFERENCES uploads (firm_id, client_id, id) ON DELETE CASCADE
);
CREATE INDEX ON documents (firm_id, client_id, period);
CREATE INDEX ON documents (firm_id, client_id, upload_id);

CREATE TABLE runs (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id       uuid NOT NULL,
    client_id     uuid NOT NULL,
    period        text NOT NULL CHECK (period ~ '^\d{4}-(0[1-9]|1[0-2])$'),
    tolerance     numeric(6, 2) NOT NULL DEFAULT 1 CHECK (tolerance BETWEEN 0 AND 10),
    status        text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    requested_by  uuid NOT NULL,
    attempts      integer NOT NULL DEFAULT 0,
    lease_until   timestamptz,
    summary       jsonb,
    error         text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    started_at    timestamptz,
    finished_at   timestamptz,
    UNIQUE (firm_id, client_id, id),
    FOREIGN KEY (firm_id, client_id) REFERENCES clients (firm_id, id),
    FOREIGN KEY (firm_id, requested_by) REFERENCES users (firm_id, id)
);
CREATE INDEX ON runs (firm_id, client_id, created_at DESC);
CREATE INDEX ON runs (firm_id, started_at DESC);
CREATE INDEX ON runs (created_at) WHERE status IN ('queued', 'running');

-- Results keep a copy of both documents, so a finished run still shows what it saw after a re-upload.
CREATE TABLE run_items (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    firm_id     uuid NOT NULL,
    client_id   uuid NOT NULL,
    run_id      uuid NOT NULL,
    bucket      text NOT NULL,
    itc         numeric(16, 2) NOT NULL,
    gstin       text NOT NULL,
    supplier    text NOT NULL,
    score       integer NOT NULL,
    reasons     jsonb NOT NULL,
    action      text NOT NULL,
    claim_by    date NOT NULL,
    books       jsonb,
    portal      jsonb,
    FOREIGN KEY (firm_id, client_id, run_id) REFERENCES runs (firm_id, client_id, id) ON DELETE CASCADE
);
CREATE INDEX ON run_items (firm_id, run_id, bucket, id);

-- What a person decided about a suggested pair. Append-only: the latest row wins and no role may change
-- or delete one. Keyed by what the documents say, not by row id, so a re-upload does not lose decisions.
CREATE TABLE decisions (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    firm_id     uuid NOT NULL,
    client_id   uuid NOT NULL,
    period      text NOT NULL,
    books_key   text NOT NULL,
    portal_key  text NOT NULL,
    verdict     text NOT NULL CHECK (verdict IN ('same', 'different')),
    note        text NOT NULL DEFAULT '',
    decided_by  uuid NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (firm_id, client_id) REFERENCES clients (firm_id, id),
    FOREIGN KEY (firm_id, decided_by) REFERENCES users (firm_id, id)
);
CREATE INDEX ON decisions (firm_id, client_id, id);

RESET ROLE;
RESET search_path;
