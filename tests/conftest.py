"""Tests run against a real Postgres. `make test` starts one; set MILAAN_TEST_SERVER to use another.

Migrations run as `milaan_migrator`, which is NOT a superuser: it has CREATEROLE and owns the test database,
which is what managed Postgres gives you. If a migration needed more than that, every test would fail.
"""

import os
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from milaan.api import create_app
from milaan.cli import create_firm
from milaan.config import Settings
from milaan.db import Identity, migrate, open_pool
from milaan.synth import make_gstin

SERVER = os.environ.get("MILAAN_TEST_SERVER", "postgresql://postgres:local-admin@127.0.0.1:55432/postgres")
DB = "milaan_test"
PASSWORD = "correct-horse-battery"


def url(user: str, password: str) -> str:
    return make_conninfo(SERVER, user=user, password=password, dbname=DB)


@pytest.fixture(scope="session")
def database():
    # Roles belong to the whole server, so use passwords that match docker compose and leave it usable.
    with psycopg.connect(SERVER, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'milaan_migrator'").fetchone():
            conn.execute("CREATE ROLE milaan_migrator LOGIN CREATEROLE NOSUPERUSER PASSWORD 'local-migrator'")
        # A server where a superuser has already made the roles: let the migrator administer them.
        for (role,) in conn.execute(
            "SELECT rolname FROM pg_roles WHERE rolname LIKE 'milaan\\_%' AND rolname <> 'milaan_migrator'"
        ).fetchall():
            conn.execute(f"GRANT {role} TO milaan_migrator WITH ADMIN OPTION")
        conn.execute(f"CREATE DATABASE {DB} OWNER milaan_migrator")
    admin = url("milaan_migrator", "local-migrator")
    migrate(admin, "local-api", "local-worker")
    yield SimpleNamespace(
        admin=admin,
        superuser=make_conninfo(SERVER, dbname=DB),
        api=url("milaan_api", "local-api"),
        worker=url("milaan_worker", "local-worker"),
    )


@pytest.fixture(scope="session")
def settings(database):
    return Settings(database_url=database.api, jwt_secret="t" * 32, pool_size=4)


@pytest.fixture(scope="session")
def worker_settings(database):
    return Settings(database_url=database.worker, jwt_secret="")


@pytest.fixture(scope="session")
def api(settings):
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.fixture(scope="session")
def api_pool(database):
    with open_pool(database.api, 4) as pool:
        yield pool


@pytest.fixture(scope="session")
def worker_pool(database):
    with open_pool(database.worker, 4) as pool:
        yield pool


@pytest.fixture
def superuser(database):
    """Sees everything. Used only to check what is really in the tables."""
    with psycopg.connect(
        database.superuser, autocommit=True, row_factory=psycopg.rows.dict_row, options="-c search_path=milaan"
    ) as conn:
        yield conn


@pytest.fixture(autouse=True)
def empty_queue(request):
    """Leftover runs from one test must not be claimed by the next."""
    if "database" in request.fixturenames:
        with psycopg.connect(request.getfixturevalue("database").superuser, autocommit=True) as conn:
            conn.execute("DELETE FROM milaan.runs WHERE status IN ('queued', 'running')")


@pytest.fixture
def make_firm(api, database, rng):
    """A firm with a partner, one staff member, and two clients; the staff member is assigned to the first."""

    def build():
        code = f"firm-{uuid.uuid4().hex[:8]}"
        firm_id = create_firm(database.admin, code, code.title(), "partner@firm.test", "Partner", PASSWORD)

        def login(email):
            r = api.post("/api/login", json={"firm": code, "email": email, "password": PASSWORD})
            assert r.status_code == 200, r.text
            return {"Authorization": f"Bearer {r.json()['token']}"}

        partner = login("partner@firm.test")
        staff = api.post(
            "/api/users", headers=partner, json={"name": "Staff", "email": "staff@firm.test", "password": PASSWORD}
        ).json()
        clients = [
            api.post("/api/clients", headers=partner, json={"name": f"Client {n}", "gstin": make_gstin(rng)}).json()
            for n in (1, 2)
        ]
        assert api.put(f"/api/clients/{clients[0]['id']}/staff/{staff['id']}", headers=partner).status_code == 204
        partner_id = api.get("/api/me", headers=partner).json()["id"]
        return SimpleNamespace(
            id=firm_id,
            code=code,
            partner=partner,
            staff=login("staff@firm.test"),
            staff_id=staff["id"],
            clients=clients,
            as_partner=Identity(firm_id, uuid.UUID(partner_id)),
            as_staff=Identity(firm_id, uuid.UUID(staff["id"])),
            login=login,
        )

    return build


@pytest.fixture
def firm(make_firm):
    return make_firm()


@pytest.fixture
def rival(make_firm):
    return make_firm()


@pytest.fixture(scope="session")
def rng():
    import random

    return random.Random(2026)


@pytest.fixture
def load(api):
    """Upload a small register and GSTR-2B for a client and queue a run."""
    from milaan.synth import gstr2b_json, make_cases, register_csv

    def run(who, client, seed=1, invoices=60, period="2026-11"):
        cases = make_cases(seed, invoices, [period])
        books = [c.books for c in cases if c.books]
        portal = [c.portal for c in cases if c.portal and c.portal.period == period]
        for source, name, body in (
            ("books", "register.csv", register_csv(books, client["name"], period)),
            ("portal", "gstr2b.json", gstr2b_json(portal, client["gstin"], period)),
        ):
            r = api.post(
                f"/api/clients/{client['id']}/uploads",
                headers=who,
                data={"source": source, "period": period},
                files={"file": (name, body)},
            )
            assert r.status_code == 201, r.text
        r = api.post(f"/api/clients/{client['id']}/runs", headers=who, json={"period": period})
        assert r.status_code == 202, r.text
        return r.json()["id"]

    return run
