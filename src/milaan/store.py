"""SQL. Every function takes a connection from `db.tenant()`, so row-level security has already decided
which rows exist. The queries name the client they want, never the firm: there is no tenant filter to forget.
"""

import json
from dataclasses import asdict
from decimal import Decimal
from uuid import UUID

import psycopg

from .db import Identity
from .engine import Decision, Doc, Item
from .gst import lookback_start

_DOC_COLUMNS = (
    "source, period, gstin, supplier, doc_type, number, date, taxable, igst, cgst, sgst, cess, "
    "itc_available, itc_reason, reverse_charge"
)


def _json(value) -> str:
    return json.dumps(value, default=str)


def get_client(conn: psycopg.Connection, client_id: UUID) -> dict | None:
    return conn.execute("SELECT id, name, gstin FROM clients WHERE id = %s", (client_id,)).fetchone()


def list_clients(conn: psycopg.Connection) -> list[dict]:
    return conn.execute(
        """SELECT c.id, c.name, c.gstin, r.id AS run_id, r.period, r.status, r.summary
           FROM clients c LEFT JOIN LATERAL (
               SELECT id, period, status, summary FROM runs WHERE client_id = c.id ORDER BY created_at DESC LIMIT 1
           ) r ON true
           ORDER BY c.name"""
    ).fetchall()


def save_upload(
    conn: psycopg.Connection, who: Identity, client_id: UUID, source: str, period: str, filename: str, sha256: str,
    docs: list[Doc], warnings: list[str],
) -> dict:  # fmt: skip
    """Store a file's documents, replacing an earlier upload for the same month."""
    conn.execute(
        "DELETE FROM uploads WHERE client_id = %s AND source = %s AND period = %s", (client_id, source, period)
    )
    upload = conn.execute(
        """INSERT INTO uploads (firm_id, client_id, source, period, filename, sha256, doc_count, warnings, uploaded_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id, source, period, filename, doc_count, warnings, created_at""",
        (who.firm_id, client_id, source, period, filename, sha256, len(docs), _json(warnings), who.user_id),
    ).fetchone()
    # Postgres refuses COPY into a table with row-level security, so the rows travel as one JSON value.
    conn.execute(
        f"""INSERT INTO documents (firm_id, client_id, upload_id, {_DOC_COLUMNS})
            SELECT %s, %s, %s, {_DOC_COLUMNS} FROM jsonb_populate_recordset(NULL::documents, %s)""",  # noqa: S608
        (who.firm_id, client_id, upload["id"], _json([asdict(d) for d in docs])),
    )
    return upload


def list_uploads(conn: psycopg.Connection, client_id: UUID) -> list[dict]:
    return conn.execute(
        """SELECT u.id, u.source, u.period, u.filename, u.doc_count, u.warnings, u.created_at, p.name AS uploaded_by
           FROM uploads u JOIN users p ON p.id = u.uploaded_by
           WHERE u.client_id = %s ORDER BY u.period DESC, u.source""",
        (client_id,),
    ).fetchall()


def count_documents(conn: psycopg.Connection, client_id: UUID, period: str) -> int:
    return conn.execute(
        "SELECT count(*) AS n FROM documents WHERE client_id = %s AND period BETWEEN %s AND %s",
        (client_id, lookback_start(period), period),
    ).fetchone()["n"]


def open_run_count(conn: psycopg.Connection) -> int:
    return conn.execute("SELECT count(*) AS n FROM runs WHERE status IN ('queued', 'running')").fetchone()["n"]


def load_documents(conn: psycopg.Connection, client_id: UUID, period: str) -> tuple[list[Doc], list[Doc]]:
    rows = conn.execute(
        f"SELECT {_DOC_COLUMNS} FROM documents WHERE client_id = %s AND period BETWEEN %s AND %s ORDER BY id",  # noqa: S608
        (client_id, lookback_start(period), period),
    ).fetchall()
    docs = [Doc(**r) for r in rows]
    return [d for d in docs if d.source == "books"], [d for d in docs if d.source == "portal"]


def create_run(conn: psycopg.Connection, who: Identity, client_id: UUID, period: str, tolerance: Decimal) -> dict:
    return conn.execute(
        """INSERT INTO runs (firm_id, client_id, period, tolerance, requested_by) VALUES (%s, %s, %s, %s, %s)
           RETURNING id, client_id, period, status""",
        (who.firm_id, client_id, period, tolerance, who.user_id),
    ).fetchone()


def get_run(conn: psycopg.Connection, run_id: UUID) -> dict | None:
    return conn.execute(
        """SELECT id, client_id, period, tolerance, status, attempts, summary, error, created_at, finished_at
           FROM runs WHERE id = %s""",
        (run_id,),
    ).fetchone()


def finish_run(
    conn: psycopg.Connection, who: Identity, run: dict, attempt: int, items: list[Item], summary: dict
) -> bool:
    """Save results and close the run in one transaction. Returns False if another worker has taken over.

    `attempts` is the fencing token: a worker that stalls past its lease finds the number has moved on and
    writes nothing.
    """
    closed = conn.execute(
        """UPDATE runs SET status = 'done', summary = %s, error = NULL, lease_until = NULL, finished_at = now()
           WHERE id = %s AND status = 'running' AND attempts = %s""",
        (_json(summary), run["id"], attempt),
    ).rowcount
    if not closed:
        return False
    rows = [
        {"bucket": i.bucket, "itc": i.itc, "gstin": i.doc.gstin, "supplier": i.doc.supplier, "score": i.score,
         "reasons": i.reasons, "action": i.action, "claim_by": i.claim_by,
         "books": i.books and {**asdict(i.books), "key": i.books.key},
         "portal": i.portal and {**asdict(i.portal), "key": i.portal.key}}
        for i in items
    ]  # fmt: skip
    columns = "bucket, itc, gstin, supplier, score, reasons, action, claim_by, books, portal"
    conn.execute(
        f"""INSERT INTO run_items (firm_id, client_id, run_id, {columns})
            SELECT %s, %s, %s, {columns} FROM jsonb_populate_recordset(NULL::run_items, %s)""",  # noqa: S608
        (who.firm_id, run["client_id"], run["id"], _json(rows)),
    )
    return True


def fail_run(conn: psycopg.Connection, run_id: UUID, attempt: int, error: str) -> None:
    conn.execute(
        """UPDATE runs SET status = 'failed', error = %s, lease_until = NULL, finished_at = now()
           WHERE id = %s AND status = 'running' AND attempts = %s""",
        (error, run_id, attempt),
    )


def run_items(
    conn: psycopg.Connection, run_id: UUID, bucket: str | None = None, limit: int | None = None, offset: int = 0
) -> list[dict]:
    return conn.execute(
        """SELECT id, bucket, itc::text, gstin, supplier, score, reasons, action, claim_by, books, portal
           FROM run_items WHERE run_id = %s AND (%s::text IS NULL OR bucket = %s)
           ORDER BY abs(run_items.itc) DESC, id LIMIT %s OFFSET %s""",
        (run_id, bucket, bucket, limit, offset),
    ).fetchall()


def add_decision(
    conn: psycopg.Connection, who: Identity, client_id: UUID, period: str, item: dict, verdict: str, note: str
) -> dict:
    return conn.execute(
        """INSERT INTO decisions (firm_id, client_id, period, books_key, portal_key, verdict, note, decided_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, verdict, note, created_at""",
        (who.firm_id, client_id, period, item["books"]["key"], item["portal"]["key"], verdict, note, who.user_id),
    ).fetchone()


def load_decisions(conn: psycopg.Connection, client_id: UUID, period: str) -> dict[tuple[str, str], Decision]:
    """The latest verdict on each pair, leaving out anything decided for a later month than this one."""
    rows = conn.execute(
        """SELECT DISTINCT ON (books_key, portal_key) books_key, portal_key, verdict, period, u.name AS by
           FROM decisions d JOIN users u ON u.id = d.decided_by
           WHERE client_id = %s AND period <= %s ORDER BY books_key, portal_key, d.id DESC""",
        (client_id, period),
    ).fetchall()
    return {(r["books_key"], r["portal_key"]): Decision(r["verdict"], r["period"], r["by"]) for r in rows}
