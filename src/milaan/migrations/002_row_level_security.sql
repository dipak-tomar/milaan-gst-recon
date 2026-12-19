SET ROLE milaan_owner;
SET search_path = milaan;

-- The caller's role, read from the users table on every transaction rather than trusted from the token,
-- so deactivating someone cuts off their data at once even though their token is still valid.
CREATE FUNCTION app_role() RETURNS text LANGUAGE sql STABLE SET search_path = milaan, pg_temp AS $$
    SELECT role FROM users WHERE firm_id = app_firm_id() AND id = app_user_id() AND active
$$;

-- ENABLE applies policies to ordinary roles; FORCE applies them to the table owner as well.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['firms', 'users', 'clients', 'client_staff', 'uploads', 'documents',
                             'runs', 'run_items', 'decisions'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    END LOOP;
END $$;

-- Calls are wrapped as (SELECT f()) so Postgres evaluates them once per query instead of once per row.

-- Firm and people
CREATE POLICY tenant_read ON firms FOR SELECT TO milaan_app
    USING (id = (SELECT app_firm_id()));

CREATE POLICY tenant_read ON users FOR SELECT TO milaan_app
    USING (firm_id = (SELECT app_firm_id()));
CREATE POLICY partner_insert ON users FOR INSERT TO milaan_app
    WITH CHECK (firm_id = (SELECT app_firm_id()) AND (SELECT app_role()) = 'partner');
CREATE POLICY partner_update ON users FOR UPDATE TO milaan_app
    USING (firm_id = (SELECT app_firm_id()) AND (SELECT app_role()) = 'partner')
    WITH CHECK (firm_id = (SELECT app_firm_id()));

CREATE POLICY tenant_read ON client_staff FOR SELECT TO milaan_app
    USING (firm_id = (SELECT app_firm_id()));
CREATE POLICY partner_insert ON client_staff FOR INSERT TO milaan_app
    WITH CHECK (firm_id = (SELECT app_firm_id()) AND (SELECT app_role()) = 'partner');
CREATE POLICY partner_delete ON client_staff FOR DELETE TO milaan_app
    USING (firm_id = (SELECT app_firm_id()) AND (SELECT app_role()) = 'partner');

-- Clients: the one place that says who may see a client. Partners see all of the firm's clients, staff
-- see those assigned to them, a deactivated user sees none.
CREATE POLICY client_read ON clients FOR SELECT TO milaan_app
    USING (
        firm_id = (SELECT app_firm_id())
        AND CASE (SELECT app_role())
            WHEN 'partner' THEN true
            WHEN 'staff' THEN id IN (SELECT s.client_id FROM client_staff s
                                     WHERE s.firm_id = app_firm_id() AND s.user_id = app_user_id())
            ELSE false
        END
    );
CREATE POLICY partner_insert ON clients FOR INSERT TO milaan_app
    WITH CHECK (firm_id = (SELECT app_firm_id()) AND (SELECT app_role()) = 'partner');

-- Everything below a client follows it: the subquery on clients is itself filtered by the policy above.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['uploads', 'documents', 'runs', 'run_items', 'decisions'] LOOP
        EXECUTE format('CREATE POLICY client_scope ON %I FOR ALL TO milaan_app
                            USING (firm_id = (SELECT app_firm_id()) AND client_id IN (SELECT id FROM clients))
                            WITH CHECK (firm_id = (SELECT app_firm_id()) AND client_id IN (SELECT id FROM clients))', t);
    END LOOP;
END $$;

-- Restrictive policies are ANDed with the ones above: nobody can sign work with someone else's name.
CREATE POLICY own_name ON uploads AS RESTRICTIVE FOR INSERT TO milaan_app
    WITH CHECK (uploaded_by = (SELECT app_user_id()));
CREATE POLICY own_name ON runs AS RESTRICTIVE FOR INSERT TO milaan_app
    WITH CHECK (requested_by = (SELECT app_user_id()));
CREATE POLICY own_name ON decisions AS RESTRICTIVE FOR INSERT TO milaan_app
    WITH CHECK (decided_by = (SELECT app_user_id()));

-- Setting up a new firm (`milaan create-firm`) runs as the owner, which FORCE makes subject to policies
-- too. It may add one firm and its users, and can read nothing else.
CREATE POLICY provision ON firms FOR INSERT TO milaan_owner WITH CHECK (id = app_firm_id());
CREATE POLICY provision ON users FOR INSERT TO milaan_owner WITH CHECK (firm_id = app_firm_id());

-- Table privileges: each process gets only the verbs it uses.
GRANT SELECT ON firms, users, clients, client_staff, uploads, documents, runs, run_items, decisions TO milaan_app;

GRANT INSERT ON users, clients, client_staff, uploads, documents, runs, decisions TO milaan_api;
GRANT UPDATE (active) ON users TO milaan_api;
GRANT DELETE ON client_staff, uploads TO milaan_api;

GRANT UPDATE (status, lease_until, summary, error, finished_at) ON runs TO milaan_worker;
GRANT INSERT, DELETE ON run_items TO milaan_worker;

-- The two places that must look across tenants ------------------------------------------------------
-- Each is a SECURITY DEFINER function owned by a role that can see a few columns and nothing else.

GRANT SELECT (id, code) ON firms TO milaan_auth;
GRANT SELECT (id, firm_id, email, password_hash, active) ON users TO milaan_auth;
CREATE POLICY login_lookup ON firms FOR SELECT TO milaan_auth USING (true);
CREATE POLICY login_lookup ON users FOR SELECT TO milaan_auth USING (true);

GRANT SELECT (id, firm_id, requested_by, status, attempts, lease_until, created_at, started_at) ON runs
    TO milaan_dispatch;
GRANT UPDATE (status, attempts, lease_until, started_at, finished_at, error) ON runs TO milaan_dispatch;
CREATE POLICY dispatch_read ON runs FOR SELECT TO milaan_dispatch USING (true);
CREATE POLICY dispatch_claim ON runs FOR UPDATE TO milaan_dispatch USING (true) WITH CHECK (true);

GRANT CREATE ON SCHEMA milaan TO milaan_auth, milaan_dispatch;

SET ROLE milaan_auth;
CREATE FUNCTION login_lookup(p_code text, p_email text)
    RETURNS TABLE (user_id uuid, firm_id uuid, password_hash text)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = milaan, pg_temp AS $$
    SELECT u.id, u.firm_id, u.password_hash
    FROM users u JOIN firms f ON f.id = u.firm_id
    WHERE f.code = p_code AND u.email = p_email AND u.active
$$;
REVOKE ALL ON FUNCTION login_lookup(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION login_lookup(text, text) TO milaan_api;

SET ROLE milaan_dispatch;
-- Hands the worker one run: just ids, never client data. The worker then opens a normal tenant
-- transaction as the person who asked for the run, so a run can read only what that person could.
--
-- The firm served longest ago goes first, so one firm queueing hundreds of runs on the 14th does not
-- hold up everyone else. A run whose worker died is picked up again when its lease expires.
CREATE FUNCTION claim_run(p_lease interval, p_max_attempts integer)
    RETURNS TABLE (run_id uuid, firm_id uuid, requested_by uuid, attempt integer)
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = milaan, pg_temp AS $$
#variable_conflict use_column
BEGIN
    UPDATE runs SET status = 'failed', finished_at = now(), lease_until = NULL,
                    error = 'This run was started several times and never finished.'
    WHERE status = 'running' AND lease_until < now() AND attempts >= p_max_attempts;

    RETURN QUERY
    UPDATE runs r SET status = 'running', attempts = r.attempts + 1, started_at = clock_timestamp(),
                      lease_until = now() + p_lease
    WHERE r.id = (
        SELECT q.id FROM runs q
        WHERE q.status = 'queued' OR (q.status = 'running' AND q.lease_until < now())
        ORDER BY (SELECT max(s.started_at) FROM runs s WHERE s.firm_id = q.firm_id) NULLS FIRST, q.created_at
        LIMIT 1
        FOR UPDATE OF q SKIP LOCKED
    )
    RETURNING r.id, r.firm_id, r.requested_by, r.attempts;
END $$;
REVOKE ALL ON FUNCTION claim_run(interval, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION claim_run(interval, integer) TO milaan_worker;

SET ROLE milaan_owner;
REVOKE CREATE ON SCHEMA milaan FROM milaan_auth, milaan_dispatch;

RESET ROLE;
RESET search_path;
