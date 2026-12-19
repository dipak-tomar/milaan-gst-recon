"""Read the Postgres catalog and fail if any table, now or later, breaks the isolation rules.

A new table without a policy is the usual way tenant isolation rots. These tests list tables from the
catalog rather than by name, so a table added next year is covered without anyone remembering to.
"""

import psycopg
import pytest

ROLES = ("milaan_owner", "milaan_app", "milaan_api", "milaan_worker", "milaan_auth", "milaan_dispatch")


def test_every_table_has_forced_row_level_security(superuser):
    tables = superuser.execute(
        """SELECT relname, relrowsecurity AS enabled, relforcerowsecurity AS forced,
                  (SELECT count(*) FROM pg_policy WHERE polrelid = c.oid) AS policies
           FROM pg_class c WHERE relnamespace = 'milaan'::regnamespace AND relkind IN ('r', 'p')"""
    ).fetchall()
    assert len(tables) >= 9
    assert [t["relname"] for t in tables if not (t["enabled"] and t["forced"] and t["policies"])] == []


def test_no_role_can_bypass_policies(superuser):
    rows = superuser.execute(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s) AND (rolsuper OR rolbypassrls OR rolcreaterole)",
        (list(ROLES),),
    ).fetchall()
    assert rows == []


def test_login_roles_are_not_members_of_a_privileged_role(superuser):
    for login in ("milaan_api", "milaan_worker"):
        for other in ("milaan_owner", "milaan_auth", "milaan_dispatch"):
            row = superuser.execute("SELECT pg_has_role(%s, %s, 'MEMBER') AS m", (login, other)).fetchone()
            assert not row["m"], f"{login} can become {other}"


def test_foreign_keys_between_tenant_tables_carry_the_firm(superuser):
    """Postgres skips RLS when it checks a foreign key, so the key itself must pin the firm."""
    rows = superuser.execute(
        """SELECT conrelid::regclass::text AS child, conname,
                  (SELECT array_agg(attname::text) FROM pg_attribute
                   WHERE attrelid = conrelid AND attnum = ANY(conkey)) AS columns
           FROM pg_constraint WHERE contype = 'f' AND connamespace = 'milaan'::regnamespace"""
    ).fetchall()
    assert len(rows) >= 12
    assert [r for r in rows if "firm_id" not in r["columns"]] == []


def test_unique_constraints_do_not_reveal_other_firms(superuser):
    """A unique column without firm_id lets one firm probe for another's values through duplicate-key errors."""
    rows = superuser.execute(
        """SELECT conrelid::regclass::text AS tbl, conname,
                  (SELECT array_agg(attname::text) FROM pg_attribute
                   WHERE attrelid = conrelid AND attnum = ANY(conkey)) AS columns
           FROM pg_constraint WHERE contype IN ('u', 'p') AND connamespace = 'milaan'::regnamespace"""
    ).fetchall()
    allowed = {("firms", ("code",))}  # set only by the operator, when a firm is created
    leaks = [
        r
        for r in rows
        if "firm_id" not in r["columns"]
        and r["columns"] != ["id"]
        and (r["tbl"].split(".")[-1], tuple(r["columns"])) not in allowed
    ]
    assert leaks == []


def test_security_definer_functions_are_the_ones_we_know(superuser):
    rows = superuser.execute(
        """SELECT proname, proowner::regrole::text AS owner, proconfig,
                  has_function_privilege('milaan_api', oid, 'EXECUTE') AS api,
                  has_function_privilege('milaan_worker', oid, 'EXECUTE') AS worker
           FROM pg_proc WHERE pronamespace = 'milaan'::regnamespace AND prosecdef ORDER BY proname"""
    ).fetchall()
    assert [(r["proname"], r["owner"], r["api"], r["worker"]) for r in rows] == [
        ("app_role", "milaan_auth", True, True),  # the caller's own role, nothing else
        ("claim_run", "milaan_dispatch", False, True),
        ("login_lookup", "milaan_auth", True, False),
    ]
    assert all(r["proconfig"] == ["search_path=milaan, pg_temp"] for r in rows)


@pytest.mark.parametrize("verb", ["UPDATE", "DELETE", "TRUNCATE"])
def test_decisions_are_append_only(superuser, verb):
    for role in ("milaan_api", "milaan_worker"):
        row = superuser.execute("SELECT has_table_privilege(%s, 'milaan.decisions', %s) AS p", (role, verb)).fetchone()
        assert not row["p"]


def test_migrations_were_applied_without_a_superuser(database):
    with psycopg.connect(database.admin) as conn:
        assert conn.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone() == (
            False,
            False,
        )
