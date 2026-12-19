"""Try to cross the tenant boundary in every way we can think of, as the real application roles.

Most of these speak SQL directly. They stand for the day someone ships a handler with a missing check:
the query is wrong, and the answer is still zero rows or an error.
"""

import uuid

import psycopg
import pytest

from milaan.db import Identity, tenant
from milaan.worker import process_next

CLIENT_TABLES = ("uploads", "documents", "runs", "run_items", "decisions")
ALL_TABLES = ("firms", "users", "clients", "client_staff", *CLIENT_TABLES)


@pytest.fixture
def two_firms(api, firm, rival, load, worker_pool, worker_settings):
    """Both firms have data in every table."""
    for f, seed in ((firm, 1), (rival, 2)):
        run = load(f.partner, f.clients[0], seed=seed)
        assert process_next(worker_pool, worker_settings)
        item = next(
            i
            for i in api.get(f"/api/runs/{run}/items?bucket=review", headers=f.partner).json()
            if i["books"] and i["portal"]
        )
        r = api.post(f"/api/runs/{run}/decisions", headers=f.partner, json={"item_id": item["id"], "verdict": "same"})
        assert r.status_code == 201, r.text
        f.run, f.item = run, item["id"]
    return firm, rival


def count(conn, table, where="true", args=()):
    return conn.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}", args).fetchone()["n"]


# Reading ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("table", ALL_TABLES)
def test_a_query_with_no_tenant_filter_returns_only_own_rows(table, two_firms, api_pool, superuser):
    ours, theirs = two_firms
    firm_column = "id" if table == "firms" else "firm_id"
    expected = count(superuser, table, f"{firm_column} = %s", (ours.id,))
    assert expected > 0 and count(superuser, table, f"{firm_column} = %s", (theirs.id,)) > 0
    with tenant(api_pool, ours.as_partner) as conn:
        assert count(conn, table) == expected
        assert count(conn, table, f"{firm_column} = %s", (theirs.id,)) == 0


@pytest.mark.parametrize("table", ALL_TABLES)
def test_without_a_tenant_there_are_no_rows(table, two_firms, api_pool, worker_pool):
    for pool in (api_pool, worker_pool):
        with pool.connection() as conn:
            assert count(conn, table) == 0


@pytest.mark.parametrize("table", ALL_TABLES)
def test_the_table_owner_is_confined_too(table, two_firms, database):
    with psycopg.connect(database.admin, options="-c search_path=milaan") as conn:
        conn.execute("SET ROLE milaan_owner")
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_joins_and_aggregates_do_not_leak(two_firms, api_pool):
    ours, theirs = two_firms
    with tenant(api_pool, ours.as_partner) as conn:
        rows = conn.execute("SELECT DISTINCT c.firm_id FROM documents d FULL JOIN clients c ON true").fetchall()
    assert {r["firm_id"] for r in rows} == {ours.id}


# Writing ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO clients (firm_id, name, gstin) VALUES (%(firm)s, 'x', '27AAAAA0000A1Z5')",
        "INSERT INTO users (firm_id, email, name, role, password_hash) VALUES (%(firm)s, 'a@b', 'x', 'partner', 'x')",
        "INSERT INTO client_staff (firm_id, client_id, user_id) VALUES (%(firm)s, %(client)s, %(user)s)",
        "INSERT INTO runs (firm_id, client_id, period, requested_by) VALUES (%(firm)s, %(client)s, '2026-11', %(me)s)",
        """INSERT INTO uploads (firm_id, client_id, source, period, filename, sha256, doc_count, uploaded_by)
           VALUES (%(firm)s, %(client)s, 'books', '2026-10', 'f', 'h', 0, %(me)s)""",
        """INSERT INTO decisions (firm_id, client_id, period, books_key, portal_key, verdict, decided_by)
           VALUES (%(firm)s, %(client)s, '2026-11', 'a', 'b', 'same', %(me)s)""",
    ],
)
def test_inserting_into_another_firm_is_refused(statement, two_firms, api_pool):
    ours, theirs = two_firms
    args = {
        "firm": theirs.id,
        "client": theirs.clients[0]["id"],
        "user": theirs.staff_id,
        "me": ours.as_partner.user_id,
    }
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant(api_pool, ours.as_partner) as conn:
        conn.execute(statement, args)


def test_own_firm_id_with_another_firms_client_is_refused(two_firms, api_pool):
    """The firm column is ours, so a policy on firm_id alone would let this through."""
    ours, theirs = two_firms
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant(api_pool, ours.as_partner) as conn:
        conn.execute(
            "INSERT INTO runs (firm_id, client_id, period, requested_by) VALUES (%s, %s, '2026-11', %s)",
            (ours.id, theirs.clients[0]["id"], ours.as_partner.user_id),
        )


def test_assigning_staff_to_another_firms_client_fails_on_the_composite_key(two_firms, api_pool):
    """client_staff has no policy on client_id; the (firm_id, client_id) foreign key is what stops this."""
    ours, theirs = two_firms
    with pytest.raises(psycopg.errors.ForeignKeyViolation), tenant(api_pool, ours.as_partner) as conn:
        conn.execute(
            "INSERT INTO client_staff (firm_id, client_id, user_id) VALUES (%s, %s, %s)",
            (ours.id, theirs.clients[0]["id"], ours.staff_id),
        )


def test_updates_and_deletes_touch_no_rows_of_another_firm(two_firms, api_pool, worker_pool, superuser):
    ours, theirs = two_firms
    before = {t: count(superuser, t, "firm_id = %s", (theirs.id,)) for t in ALL_TABLES if t != "firms"}
    with tenant(api_pool, ours.as_partner) as conn:
        assert conn.execute("UPDATE users SET active = false WHERE firm_id = %s", (theirs.id,)).rowcount == 0
        assert conn.execute("DELETE FROM uploads WHERE firm_id = %s", (theirs.id,)).rowcount == 0
        assert conn.execute("DELETE FROM client_staff WHERE firm_id = %s", (theirs.id,)).rowcount == 0
    with tenant(worker_pool, ours.as_partner) as conn:
        assert conn.execute("UPDATE runs SET status = 'failed' WHERE id = %s", (theirs.run,)).rowcount == 0
        assert conn.execute("DELETE FROM run_items WHERE run_id = %s", (theirs.run,)).rowcount == 0
    after = {t: count(superuser, t, "firm_id = %s", (theirs.id,)) for t in before}
    assert after == before
    assert count(superuser, "users", "firm_id = %s AND NOT active", (theirs.id,)) == 0


def test_a_row_cannot_be_moved_to_another_firm(two_firms, api_pool):
    ours, theirs = two_firms
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant(api_pool, ours.as_partner) as conn:
        conn.execute("UPDATE users SET firm_id = %s WHERE id = %s", (theirs.id, ours.staff_id))


# Inside one firm ----------------------------------------------------------------------------------


def test_staff_see_only_the_clients_assigned_to_them(two_firms, load, api_pool, api):
    ours, _ = two_firms
    load(ours.partner, ours.clients[1], seed=3)
    with tenant(api_pool, ours.as_staff) as conn:
        assert [str(r["id"]) for r in conn.execute("SELECT id FROM clients")] == [ours.clients[0]["id"]]
        for table in CLIENT_TABLES:
            assert count(conn, table) > 0
            assert count(conn, table, "client_id = %s", (ours.clients[1]["id"],)) == 0
    assert api.get(f"/api/clients/{ours.clients[1]['id']}/uploads", headers=ours.staff).status_code == 404


def test_removing_an_assignment_takes_effect_at_once(two_firms, api):
    ours, _ = two_firms
    assert api.get(f"/api/runs/{ours.run}", headers=ours.staff).status_code == 200
    api.delete(f"/api/clients/{ours.clients[0]['id']}/staff/{ours.staff_id}", headers=ours.partner)
    assert api.get(f"/api/runs/{ours.run}", headers=ours.staff).status_code == 404
    assert api.get("/api/clients", headers=ours.staff).json() == []


def test_a_deactivated_user_with_a_valid_token_sees_nothing(two_firms, api, api_pool):
    ours, _ = two_firms
    r = api.patch(f"/api/users/{ours.staff_id}", headers=ours.partner, json={"active": False})
    assert r.status_code == 200
    for path in ("me", "users", "clients", f"runs/{ours.run}"):
        assert api.get(f"/api/{path}", headers=ours.staff).status_code == 401
    with tenant(api_pool, ours.as_staff) as conn:
        assert {t: count(conn, t) for t in ALL_TABLES} == dict.fromkeys(ALL_TABLES, 0)


def test_staff_cannot_do_partner_work(firm, api, rng):
    from milaan.synth import make_gstin

    assert api.post("/api/clients", headers=firm.staff, json={"name": "x", "gstin": make_gstin(rng)}).status_code == 403
    new = {"name": "x", "email": "x@firm.test", "password": "long-enough-password", "role": "partner"}
    assert api.post("/api/users", headers=firm.staff, json=new).status_code == 403
    # Giving themselves another client:
    path = f"/api/clients/{firm.clients[1]['id']}/staff/{firm.staff_id}"
    assert api.put(path, headers=firm.staff).status_code == 403


def test_nobody_can_sign_for_someone_else(two_firms, api_pool):
    ours, _ = two_firms
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant(api_pool, ours.as_staff) as conn:
        conn.execute(
            """INSERT INTO decisions (firm_id, client_id, period, books_key, portal_key, verdict, decided_by)
               VALUES (%s, %s, '2026-11', 'a', 'b', 'same', %s)""",
            (ours.id, ours.clients[0]["id"], ours.as_partner.user_id),
        )


# The process around the database ------------------------------------------------------------------


def test_a_pooled_connection_keeps_no_tenant(two_firms, database):
    from milaan.db import open_pool

    ours, _ = two_firms
    with open_pool(database.api, 1) as pool:  # one connection, so the second use is the same one
        with tenant(pool, ours.as_partner) as conn:
            pid = conn.info.backend_pid
            assert count(conn, "clients") == 2
        with pool.connection() as conn:
            assert conn.info.backend_pid == pid
            assert count(conn, "clients") == 0


def test_a_user_id_from_one_firm_with_another_firms_id_sees_nothing(two_firms, api_pool):
    ours, theirs = two_firms
    with tenant(api_pool, Identity(theirs.id, ours.as_partner.user_id)) as conn:
        assert {t: count(conn, t) for t in ALL_TABLES} == dict.fromkeys(ALL_TABLES, 0)


def test_the_worker_cannot_look_up_logins_and_the_api_cannot_claim_runs(api_pool, worker_pool):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), worker_pool.connection() as conn:
        conn.execute("SELECT * FROM login_lookup('a', 'b')")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), api_pool.connection() as conn:
        conn.execute("SELECT * FROM claim_run('1 minute', 3)")


# Over HTTP ----------------------------------------------------------------------------------------


def test_every_endpoint_answers_404_for_another_firms_ids(two_firms, api):
    ours, theirs = two_firms
    client, run = theirs.clients[0]["id"], theirs.run
    upload = {"data": {"source": "books", "period": "2026-11"}, "files": {"file": ("a.csv", b"x")}}
    calls = [
        ("GET", f"/api/clients/{client}/uploads", {}),
        ("POST", f"/api/clients/{client}/uploads", upload),
        ("POST", f"/api/clients/{client}/runs", {"json": {"period": "2026-11"}}),
        ("PUT", f"/api/clients/{client}/staff/{ours.staff_id}", {}),
        ("PUT", f"/api/clients/{ours.clients[0]['id']}/staff/{theirs.staff_id}", {}),
        ("PATCH", f"/api/users/{theirs.staff_id}", {"json": {"active": False}}),
        ("GET", f"/api/runs/{run}", {}),
        ("GET", f"/api/runs/{run}/items", {}),
        ("GET", f"/api/runs/{run}/chase", {}),
        ("GET", f"/api/runs/{run}/working-paper.xlsx", {}),
        ("POST", f"/api/runs/{run}/decisions", {"json": {"item_id": theirs.item, "verdict": "same"}}),
        # Their item through our own run:
        ("POST", f"/api/runs/{ours.run}/decisions", {"json": {"item_id": theirs.item, "verdict": "same"}}),
    ]
    for method, path, kwargs in calls:
        r = api.request(method, path, headers=ours.partner, **kwargs)
        assert r.status_code == 404, f"{method} {path}: {r.status_code} {r.text}"
        missing = path
        for theirs_id in (client, run, theirs.staff_id):
            missing = missing.replace(str(theirs_id), str(uuid.uuid4()))
        if missing != path:  # and an id that never existed gets exactly the same answer
            assert api.request(method, missing, headers=ours.partner, **kwargs).text == r.text


def test_two_firms_can_have_the_same_client_without_knowing(firm, rival, api):
    gstin = firm.clients[0]["gstin"]
    r = api.post("/api/clients", headers=rival.partner, json={"name": "Moved accountants", "gstin": gstin})
    assert r.status_code == 201
    assert api.post("/api/clients", headers=rival.partner, json={"name": "Again", "gstin": gstin}).status_code == 409


def test_tokens_must_be_signed(firm, api):
    from milaan.security import issue_token

    forged = issue_token(firm.as_partner, "another-secret-that-is-long-enough!!", 10)
    assert api.get("/api/clients", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    assert api.get("/api/clients").status_code == 401
    assert api.get("/api/clients", headers={"Authorization": "Bearer nonsense"}).status_code == 401
