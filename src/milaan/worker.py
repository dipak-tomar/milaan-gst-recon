"""Takes queued runs one at a time. Start more copies to go faster; Postgres is the queue."""

import logging
import signal
import threading
import time
from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool

from . import store
from .config import Settings
from .db import Identity, assert_role_is_confined, is_migrated, open_pool, tenant
from .engine import TooManyLookalikes, reconcile, summarise

MAX_DOCUMENTS = 200_000  # read into memory for one run

log = logging.getLogger("milaan.worker")


def process_next(pool: ConnectionPool, settings: Settings) -> bool:
    """Claim and finish one run. Returns False if there was nothing to do."""
    with pool.connection() as conn:
        job = conn.execute(
            "SELECT * FROM claim_run(make_interval(secs => %s), %s)",
            (settings.run_lease_seconds, settings.run_max_attempts),
        ).fetchone()
    if not job:
        return False

    # From here on the worker is the person who asked: it can read exactly what they can, no more.
    who = Identity(job["firm_id"], job["requested_by"])
    started = time.perf_counter()
    try:
        with tenant(pool, who) as conn:
            run = store.get_run(conn, job["run_id"])
            if run is None:  # they lost access to the client after asking
                log.warning("run %s: requester can no longer see this client", job["run_id"])
                return True
            if store.count_documents(conn, run["client_id"], run["period"]) > MAX_DOCUMENTS:
                store.fail_run(conn, run["id"], job["attempt"], f"More than {MAX_DOCUMENTS:,} documents to compare.")
                return True
            books, portal = store.load_documents(conn, run["client_id"], run["period"])
            decisions = store.load_decisions(conn, run["client_id"], run["period"])
        items = reconcile(books, portal, run["period"], run["tolerance"], decisions)
        with tenant(pool, who) as conn:
            saved = store.finish_run(conn, who, run, job["attempt"], items, summarise(items))
        log.info("run %s: %s in %.2fs (%d books, %d portal)", run["id"], "done" if saved else "superseded",
                 time.perf_counter() - started, len(books), len(portal))  # fmt: skip
    except TooManyLookalikes as e:
        with tenant(pool, who) as conn:
            store.fail_run(conn, job["run_id"], job["attempt"], str(e))
    except Exception:
        log.exception("run %s failed", job["run_id"])
        with tenant(pool, who) as conn:
            store.fail_run(conn, job["run_id"], job["attempt"], "Something went wrong while reconciling. Run it again.")
    return True


def _database_is_ready(pool: ConnectionPool) -> bool:
    """False while the database is starting or migrations have not run. An unsafe role is fatal."""
    try:
        with pool.connection(timeout=5) as conn:
            assert_role_is_confined(conn)
            return is_migrated(conn)
    except psycopg.Error as e:
        log.info("waiting for the database: %s", e)
        return False


def main(settings: Settings) -> None:
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())

    pool = open_pool(settings.database_url, size=2)
    heartbeat = Path(settings.worker_heartbeat_file)
    while not stop.is_set() and not _database_is_ready(pool):
        heartbeat.touch()
        stop.wait(settings.worker_poll_seconds)
    if not stop.is_set():
        log.info("worker ready")
    while not stop.is_set():
        heartbeat.touch()
        try:
            busy = process_next(pool, settings)
        except Exception:  # the database is away; the liveness probe decides when to give up on this pod
            log.exception("could not reach the queue")
            busy = False
        if not busy:
            stop.wait(settings.worker_poll_seconds)
    pool.close()
    log.info("worker stopped")
