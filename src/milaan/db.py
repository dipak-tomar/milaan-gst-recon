"""Database access. Every tenant query in the app goes through `tenant()`."""

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from typing import NamedTuple
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

MIGRATION_LOCK = 7_206_215  # any constant: stops two migration jobs running at once


class Identity(NamedTuple):
    firm_id: UUID
    user_id: UUID


class UnsafeRoleError(RuntimeError):
    """The process is connected as a role that row-level security does not apply to."""


def open_pool(url: str, size: int) -> ConnectionPool:
    return ConnectionPool(
        url,
        min_size=1,
        max_size=size,
        kwargs={"row_factory": dict_row, "options": "-c search_path=milaan"},
        check=ConnectionPool.check_connection,
        open=True,
    )


@contextmanager
def tenant(pool: ConnectionPool, who: Identity) -> Iterator[psycopg.Connection]:
    """One transaction that can see only what `who` may see.

    The settings are local to the transaction (the `true` argument), so a pooled connection goes back
    with no tenant attached. Code that forgets to use this sees zero rows, not everyone's.
    """
    with pool.connection() as conn, conn.transaction():
        conn.execute(
            "SELECT set_config('app.firm_id', %s, true), set_config('app.user_id', %s, true)",
            (str(who.firm_id), str(who.user_id)),
        )
        yield conn


def assert_role_is_confined(conn: psycopg.Connection) -> None:
    """Refuse to serve if this role could skip row-level security.

    Superusers and BYPASSRLS roles ignore policies silently, and a pasted admin connection string is an
    easy mistake. Readiness fails instead, so Kubernetes never sends such a pod any traffic.
    """
    row = conn.execute(
        """SELECT current_user AS name, rolsuper OR rolbypassrls AS bypasses,
                  EXISTS (SELECT FROM pg_tables WHERE schemaname = 'milaan'
                          AND pg_has_role(current_user, tableowner, 'MEMBER')) AS owns
           FROM pg_roles WHERE rolname = current_user"""
    ).fetchone()
    if row["bypasses"] or row["owns"]:
        raise UnsafeRoleError(f"database role {row['name']!r} can bypass row-level security")


# Migrations ----------------------------------------------------------------------------------------


def _migration_files() -> list[tuple[str, str]]:
    folder = resources.files("milaan") / "migrations"
    return sorted((f.name, f.read_text()) for f in folder.iterdir() if f.name.endswith(".sql"))


def latest_migration() -> str:
    return _migration_files()[-1][0]


def is_migrated(conn: psycopg.Connection) -> bool:
    if conn.execute("SELECT to_regclass('public.milaan_migrations') AS t").fetchone()["t"] is None:
        return False
    row = conn.execute("SELECT max(name) AS name FROM public.milaan_migrations").fetchone()
    return row["name"] is not None and row["name"] >= latest_migration()


def migrate(admin_url: str, api_password: str, worker_password: str) -> list[str]:
    """Apply pending migrations, each in its own transaction, and set the login passwords."""
    applied = []
    with psycopg.connect(admin_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK,))
        conn.execute(
            """CREATE TABLE IF NOT EXISTS public.milaan_migrations (
                   name text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"""
        )
        done = {r["name"]: r["sha256"] for r in conn.execute("SELECT name, sha256 FROM public.milaan_migrations")}
        for name, body in _migration_files():
            digest = hashlib.sha256(body.encode()).hexdigest()
            if name in done:
                if done[name] != digest:
                    raise RuntimeError(f"{name} was edited after it was applied; add a new migration instead")
                continue
            with conn.transaction():
                conn.execute(body)
                conn.execute("INSERT INTO public.milaan_migrations (name, sha256) VALUES (%s, %s)", (name, digest))
            applied.append(name)
        conn.execute("GRANT SELECT ON public.milaan_migrations TO milaan_app")
        for role, password in (("milaan_api", api_password), ("milaan_worker", worker_password)):
            conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
    return applied
