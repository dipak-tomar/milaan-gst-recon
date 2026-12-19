-- firms, users and client_staff were readable by anyone holding a firm id, including a deactivated user whose
-- token had not expired: they lost client data at once but could still list colleagues and assignments.
-- Now every policy requires an active caller.
--
-- The policy on users has to ask app_role(), which itself reads users. As a SECURITY DEFINER function owned by
-- milaan_auth it reads under that role's policy instead, so there is no recursion. It takes no arguments and
-- returns only the caller's own role.
SET ROLE milaan_owner;
SET search_path = milaan;

GRANT SELECT (role) ON users TO milaan_auth;
CREATE OR REPLACE FUNCTION app_role() RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = milaan, pg_temp AS $$
    SELECT role FROM users WHERE firm_id = app_firm_id() AND id = app_user_id() AND active
$$;
REVOKE ALL ON FUNCTION app_role() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_role() TO milaan_app;

ALTER POLICY tenant_read ON firms
    USING (id = (SELECT app_firm_id()) AND (SELECT app_role()) IS NOT NULL);
ALTER POLICY tenant_read ON users
    USING (firm_id = (SELECT app_firm_id()) AND (SELECT app_role()) IS NOT NULL);
ALTER POLICY tenant_read ON client_staff
    USING (firm_id = (SELECT app_firm_id()) AND (SELECT app_role()) IS NOT NULL);

GRANT CREATE ON SCHEMA milaan TO milaan_auth;
RESET ROLE;
ALTER FUNCTION milaan.app_role() OWNER TO milaan_auth;
SET ROLE milaan_owner;
REVOKE CREATE ON SCHEMA milaan FROM milaan_auth;
RESET ROLE;
RESET search_path;
