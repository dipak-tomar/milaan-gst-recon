"""The whole path: upload, queue, worker, results, decision, next run, export."""

import io
from decimal import Decimal

import openpyxl
import psycopg
import pytest
from fastapi.testclient import TestClient

from milaan.api import create_app
from milaan.config import Settings
from milaan.db import tenant
from milaan.worker import process_next

PASSWORD = "correct-horse-battery"


def test_from_upload_to_claim(api, firm, load, worker_pool, worker_settings):
    client = firm.clients[0]
    run = load(firm.staff, client, invoices=200)
    assert api.get(f"/api/runs/{run}", headers=firm.staff).json()["status"] == "queued"
    assert process_next(worker_pool, worker_settings)

    r = api.get(f"/api/runs/{run}", headers=firm.staff).json()
    assert r["status"] == "done"
    claim, review = r["summary"]["claim"], r["summary"]["review"]
    assert claim["count"] > 100 and review["count"] > 0

    # Confirm one suggestion: it moves from review to claim, for the smaller of the two amounts.
    items = api.get(f"/api/runs/{run}/items?bucket=review", headers=firm.staff).json()
    item = next(i for i in items if i["books"] and i["portal"] and Decimal(i["itc"]) > 0)
    body = {"item_id": item["id"], "verdict": "same", "note": "checked the bill"}
    assert api.post(f"/api/runs/{run}/decisions", headers=firm.staff, json=body).status_code == 201
    again = api.post(f"/api/clients/{client['id']}/runs", headers=firm.staff, json={"period": "2026-11"}).json()["id"]
    assert process_next(worker_pool, worker_settings)
    after = api.get(f"/api/runs/{again}", headers=firm.staff).json()["summary"]
    assert after["claim"]["count"] == claim["count"] + 1
    assert after["review"]["count"] == review["count"] - 1
    assert Decimal(after["claim"]["itc"]) == Decimal(claim["itc"]) + Decimal(item["itc"])
    # The earlier run still shows what it saw.
    assert api.get(f"/api/runs/{run}", headers=firm.staff).json()["summary"]["claim"] == claim


def test_chase_list_and_working_paper(api, firm, load, worker_pool, worker_settings):
    client = firm.clients[0]
    run = load(firm.partner, client, invoices=300)
    process_next(worker_pool, worker_settings)
    summary = api.get(f"/api/runs/{run}", headers=firm.partner).json()["summary"]

    chase = api.get(f"/api/runs/{run}/chase", headers=firm.partner).json()
    assert sum(s["invoices"] for s in chase) == summary["chase"]["count"] > 0
    assert sum(Decimal(s["itc"]) for s in chase) == Decimal(summary["chase"]["itc"])
    assert client["gstin"] in chase[0]["message"] and "30-11-2027" in chase[0]["message"]

    r = api.get(f"/api/runs/{run}/working-paper.xlsx", headers=firm.partner)
    book = openpyxl.load_workbook(io.BytesIO(r.content))
    assert book["To claim"].max_row == summary["claim"]["count"] + 1
    assert book["Chase suppliers"].max_row == summary["chase"]["count"] + 1


def test_supplier_names_cannot_become_formulas():
    from datetime import date, datetime

    from milaan.engine import BUCKETS
    from milaan.report import working_paper

    item = {
        "bucket": "chase", "supplier": '=HYPERLINK("http://evil","x")', "gstin": "x", "itc": Decimal(1), "reasons": ["r"],  # noqa: E501
        "action": "a", "claim_by": date(2027, 11, 30), "score": 0, "books": None, "portal": None,
    }  # fmt: skip
    run = {
        "period": "2026-11",
        "finished_at": datetime.now(),
        "summary": {b: {"count": 0, "itc": "0"} for b in BUCKETS},
    }
    paper = working_paper({"name": "=1+1", "gstin": "x"}, run, [item])
    book = openpyxl.load_workbook(io.BytesIO(paper))
    assert book["Summary"]["A1"].data_type == "s"
    assert book["Chase suppliers"]["A2"].data_type == "s"


def test_uploading_again_replaces_the_month(api, firm, load, superuser):
    client = firm.clients[0]
    load(firm.partner, client, seed=1)
    load(firm.partner, client, seed=2)
    uploads = api.get(f"/api/clients/{client['id']}/uploads", headers=firm.partner).json()
    assert len(uploads) == 2
    stored = superuser.execute("SELECT count(*) AS n FROM documents WHERE client_id = %s", (client["id"],)).fetchone()
    assert stored["n"] == sum(u["doc_count"] for u in uploads)


def test_bad_uploads_are_explained(api, firm):
    path = f"/api/clients/{firm.clients[0]['id']}/uploads"

    def send(source, name, body, period="2026-11"):
        return api.post(
            path, headers=firm.partner, data={"source": source, "period": period}, files={"file": (name, body)}
        )

    assert "not a GSTR-2B" in send("portal", "x.json", b"{}").json()["detail"]
    assert "No heading row" in send("books", "x.csv", b"a,b").json()["detail"]
    assert send("books", "x.csv", b"a,b", period="2026-13").status_code == 422


def test_big_requests_are_cut_off_before_they_are_parsed(database, firm):
    small = Settings(database_url=database.api, jwt_secret="t" * 32, max_upload_mb=1)
    path = f"/api/clients/{firm.clients[0]['id']}/uploads"
    form = {"source": "books", "period": "2026-11"}
    sent = 0

    def stream(chunks):  # no Content-Length, so only counting catches it
        nonlocal sent
        yield b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\n'
        for _ in range(chunks):
            sent += 65536
            yield b"x" * 65536

    with TestClient(create_app(small)) as api:
        big = {"file": ("x.csv", b"a" * 3 * 1024 * 1024)}
        assert api.post(path, headers=firm.partner, data=form, files=big).status_code == 413
        headers = {**firm.partner, "Content-Type": "multipart/form-data; boundary=x"}
        assert api.post(path, headers=headers, content=stream(100)).status_code == 413
        # Without a valid token even a modest file is refused, and nothing tells the caller more.
        medium = {"file": ("x.csv", b"a" * 200 * 1024)}
        assert api.post(path, data=form, files=medium).status_code == 413
        assert api.post(path, headers=firm.partner, data=form, files=medium).status_code == 422  # read, then refused


def test_a_firm_cannot_fill_the_queue(api, firm, superuser):
    client = firm.clients[0]["id"]
    superuser.execute(
        """INSERT INTO runs (firm_id, client_id, period, requested_by)
           SELECT %s, %s, '2026-11', %s FROM generate_series(1, 50)""",
        (firm.id, client, firm.as_partner.user_id),
    )
    r = api.post(f"/api/clients/{client}/runs", headers=firm.partner, json={"period": "2026-11"})
    assert r.status_code == 429


def test_create_firm_never_prints_a_password_to_a_log(database):
    import os
    import subprocess
    import sys

    def run(**env):
        args = ["create-firm", "--code", "quiet-firm", "--name", "Quiet", "--email", "p@firm.test", "--partner", "P"]
        return subprocess.run(
            [sys.executable, "-m", "milaan.cli", *args],
            env={**os.environ, "MILAAN_ADMIN_DATABASE_URL": database.admin, **env},
            capture_output=True,
            text=True,
        )

    missing = run()
    assert missing.returncode != 0 and "MILAAN_PARTNER_PASSWORD" in missing.stderr
    created = run(MILAAN_PARTNER_PASSWORD=PASSWORD)
    assert created.returncode == 0, created.stderr
    assert PASSWORD not in created.stdout + created.stderr


def test_invalid_gstin_is_refused(api, firm):
    r = api.post("/api/clients", headers=firm.partner, json={"name": "x", "gstin": "27AAPFU0939F1ZW"})
    assert r.status_code == 422 and "check digit" in r.text


def test_wrong_password_and_unknown_user_look_the_same(api, firm):
    answers = {
        api.post("/api/login", json={"firm": f, "email": e, "password": "wrong"}).text
        for f, e in ((firm.code, "partner@firm.test"), (firm.code, "nobody@firm.test"), ("no-such-firm", "a@b"))
    }
    assert len(answers) == 1


# The queue ----------------------------------------------------------------------------------------


def claim(pool, lease="1 minute", attempts=3):
    with pool.connection() as conn:
        return conn.execute("SELECT * FROM claim_run(%s::interval, %s)", (lease, attempts)).fetchone()


def test_a_busy_firm_does_not_starve_another(api, firm, rival, load, worker_pool):
    for _ in range(3):
        load(firm.partner, firm.clients[0], invoices=20)
    load(rival.partner, rival.clients[0], invoices=20)  # asked last
    assert [claim(worker_pool)["firm_id"] for _ in range(4)] == [firm.id, rival.id, firm.id, firm.id]
    assert claim(worker_pool) is None


def test_two_workers_never_take_the_same_run(firm, load, database):
    load(firm.partner, firm.clients[0], invoices=20)
    with (
        psycopg.connect(database.worker, options="-c search_path=milaan") as a,
        psycopg.connect(database.worker, options="-c search_path=milaan") as b,
    ):
        first = a.execute("SELECT * FROM claim_run('1 minute', 3)").fetchone()  # transaction still open
        assert first is not None
        assert b.execute("SELECT * FROM claim_run('1 minute', 3)").fetchone() is None


def test_a_dead_workers_run_is_taken_over_and_the_late_result_is_ignored(api, firm, load, worker_pool, worker_settings):
    from milaan import store

    run = load(firm.partner, firm.clients[0], invoices=20)
    stalled = claim(worker_pool, lease="0 seconds")
    assert stalled["attempt"] == 1
    assert process_next(worker_pool, worker_settings)  # another worker picks it up
    done = api.get(f"/api/runs/{run}", headers=firm.partner).json()
    assert (done["status"], done["attempts"]) == ("done", 2)

    with tenant(worker_pool, firm.as_partner) as conn:  # the first one wakes up and tries to save
        assert store.finish_run(conn, firm.as_partner, store.get_run(conn, stalled["run_id"]), 1, [], {}) is False
    assert api.get(f"/api/runs/{run}", headers=firm.partner).json()["summary"] == done["summary"]


def test_a_run_that_keeps_dying_is_given_up(api, firm, load, worker_pool):
    run = load(firm.partner, firm.clients[0], invoices=20)
    for _ in range(3):
        assert claim(worker_pool, lease="0 seconds")
    assert claim(worker_pool, lease="0 seconds") is None
    assert api.get(f"/api/runs/{run}", headers=firm.partner).json()["status"] == "failed"


def test_the_worker_reads_only_what_the_requester_could(api, firm, load, worker_pool, worker_settings):
    """Staff ask for a run and lose the client before it starts: the run must not be processed."""
    run = load(firm.staff, firm.clients[0], invoices=20)
    api.delete(f"/api/clients/{firm.clients[0]['id']}/staff/{firm.staff_id}", headers=firm.partner)
    assert process_next(worker_pool, worker_settings)
    assert api.get(f"/api/runs/{run}/items", headers=firm.partner).json() == []
    assert api.get(f"/api/runs/{run}", headers=firm.partner).json()["status"] == "running"


# Readiness ----------------------------------------------------------------------------------------


def test_ready_with_the_confined_role(api):
    assert api.get("/healthz").status_code == 200
    assert api.get("/readyz").json() == {"status": "ready"}


@pytest.mark.parametrize("role", ["superuser", "admin"])
def test_not_ready_with_a_role_that_could_skip_the_policies(database, role):
    unsafe = Settings(database_url=getattr(database, role), jwt_secret="t" * 32)
    with TestClient(create_app(unsafe)) as api:
        r = api.get("/readyz")
    assert r.status_code == 503 and "can bypass row-level security" in r.text


def test_not_ready_before_migrations(database, superuser):
    superuser.execute("UPDATE public.milaan_migrations SET name = '000_' || name")
    try:
        with TestClient(create_app(Settings(database_url=database.api, jwt_secret="t" * 32))) as api:
            assert api.get("/readyz").status_code == 503
    finally:
        superuser.execute("UPDATE public.milaan_migrations SET name = substr(name, 5)")


def test_migrating_again_changes_nothing(database):
    from milaan.db import migrate

    assert migrate(database.admin, "local-api", "local-worker") == []


def test_a_weak_signing_secret_is_refused():
    with pytest.raises(RuntimeError, match="32 characters"):
        create_app(Settings(jwt_secret="short"))
