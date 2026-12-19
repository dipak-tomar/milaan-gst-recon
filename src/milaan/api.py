import hashlib
import threading
from collections.abc import Iterator
from contextlib import asynccontextmanager
from decimal import Decimal
from importlib import resources
from typing import Annotated, Literal
from uuid import UUID

import jwt
import psycopg
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import store
from .config import Settings
from .db import Identity, UnsafeRoleError, assert_role_is_confined, is_migrated, open_pool, tenant
from .engine import BUCKETS
from .gst import is_valid_gstin
from .parsers import FileError, parse_gstr2b, parse_purchase_register
from .report import chase_list, working_paper
from .security import DUMMY_HASH, hash_password, issue_token, read_token, verify_password

PERIOD = r"^20\d{2}-(0[1-9]|1[0-2])$"
Period = Annotated[str, Field(pattern=PERIOD)]
bearer = HTTPBearer(auto_error=False)


MAX_OPEN_RUNS = 50
MAX_PARSING = 2  # files read at once in one process, so that their memory adds up to a known amount
TOO_LARGE = "The file is too large."


class BodyLimit:
    """Stops reading a request once it is too big, before any of it is parsed or written to disk.

    Only a signed-in caller gets the upload allowance; everyone else gets enough for a sign-in form.
    """

    def __init__(self, app, secret: str, upload_bytes: int, default_bytes: int = 64 * 1024):
        self.app, self.secret, self.upload_bytes, self.default_bytes = app, secret, upload_bytes, default_bytes

    def _limit(self, scope) -> int:
        token = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1").removeprefix("Bearer ")
        try:
            read_token(token, self.secret)
        except (ValueError, jwt.PyJWTError):
            return self.default_bytes
        return self.upload_bytes + self.default_bytes  # room for the form around the file

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit, received = self._limit(scope), 0

        async def counted():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, TOO_LARGE)  # FastAPI passes this on from its form parser
            return message

        declared = dict(scope["headers"]).get(b"content-length", b"0")
        if not declared.isdigit() or int(declared) > limit:
            return await JSONResponse({"detail": TOO_LARGE}, 413)(scope, receive, send)
        await self.app(scope, counted, send)


class Login(BaseModel):
    firm: str
    email: str
    password: str


class NewClient(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    gstin: str

    @field_validator("gstin")
    @classmethod
    def check_gstin(cls, v: str) -> str:
        v = v.strip().upper()
        if not is_valid_gstin(v):
            raise ValueError("not a valid GSTIN (the check digit does not match)")
        return v


class NewUser(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$", max_length=320)
    password: str = Field(min_length=12, max_length=200)
    role: Literal["partner", "staff"] = "staff"


class UserPatch(BaseModel):
    active: bool


class NewRun(BaseModel):
    period: Period
    tolerance: Decimal = Field(default=Decimal(1), ge=0, le=10)


class NewDecision(BaseModel):
    item_id: int
    verdict: Literal["same", "different"]
    note: str = Field(default="", max_length=1000)


def identify(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> Identity:
    try:
        return read_token(credentials.credentials, request.app.state.settings.jwt_secret)
    except (AttributeError, ValueError, jwt.PyJWTError):
        raise HTTPException(401, "Sign in again.", {"WWW-Authenticate": "Bearer"}) from None


Who = Annotated[Identity, Depends(identify)]


def tenant_connection(request: Request, who: Who) -> Iterator[psycopg.Connection]:
    with tenant(request.app.state.pool, who) as conn:
        # The policies already hide everything from an inactive user; this gives them a clear answer as well.
        if conn.execute("SELECT app_role() AS role").fetchone()["role"] is None:
            raise HTTPException(401, "This account is no longer active.")
        yield conn


# scope="function" ends the transaction before the response is sent, so a 201 means it is committed.
Conn = Annotated[psycopg.Connection, Depends(tenant_connection, scope="function")]


def found(row: dict | None, what: str) -> dict:
    """A row that belongs to someone else and a row that does not exist look the same: both are 404."""
    if row is None:
        raise HTTPException(404, f"No such {what}.")
    return row


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    if len(settings.jwt_secret) < 32:
        raise RuntimeError("MILAAN_JWT_SECRET must be at least 32 characters")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.pool = open_pool(settings.database_url, settings.pool_size)
        yield
        app.state.pool.close()

    parsing = threading.BoundedSemaphore(MAX_PARSING)
    app = FastAPI(title="Milaan", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings

    # Added first, so it sits inside the middleware below, which would wrap its 413 in an exception group.
    app.add_middleware(BodyLimit, secret=settings.jwt_secret, upload_bytes=settings.max_upload_mb * 1024 * 1024)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith(("/docs", "/openapi")):
            response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(psycopg.errors.InsufficientPrivilege)
    def refused(request: Request, exc: psycopg.errors.InsufficientPrivilege):
        # Postgres said no: either a policy's WITH CHECK or a missing table privilege.
        return Response('{"detail":"You are not allowed to do this."}', 403, media_type="application/json")

    # Health ------------------------------------------------------------------------------------------

    @app.get("/healthz", tags=["health"])
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"])
    def readyz():
        """Ready only when the schema is migrated and this process cannot bypass row-level security."""
        try:
            with app.state.pool.connection(timeout=2) as conn:
                assert_role_is_confined(conn)
                if not is_migrated(conn):
                    raise HTTPException(503, "migrations have not run yet")
        except UnsafeRoleError as e:
            raise HTTPException(503, str(e)) from e
        except psycopg.Error as e:
            raise HTTPException(503, "database unavailable") from e
        return {"status": "ready"}

    # People ------------------------------------------------------------------------------------------

    @app.post("/api/login", tags=["people"])
    def login(body: Login):
        with app.state.pool.connection() as conn:
            row = conn.execute(
                "SELECT * FROM login_lookup(%s, %s)", (body.firm.strip().lower(), body.email.strip().lower())
            ).fetchone()
        ok = verify_password(body.password, row["password_hash"] if row else DUMMY_HASH)
        if not (row and ok):
            raise HTTPException(401, "Firm code, email or password is wrong.")
        return {
            "token": issue_token(Identity(row["firm_id"], row["user_id"]), settings.jwt_secret, settings.token_minutes)
        }

    @app.get("/api/me", tags=["people"])
    def me(conn: Conn, who: Who):
        return conn.execute(
            """SELECT u.id, u.name, u.email, u.role, f.name AS firm
               FROM users u JOIN firms f ON f.id = u.firm_id WHERE u.id = %s""",
            (who.user_id,),
        ).fetchone()

    @app.get("/api/users", tags=["people"])
    def users(conn: Conn):
        return conn.execute("SELECT id, name, email, role, active FROM users ORDER BY name").fetchall()

    @app.post("/api/users", status_code=201, tags=["people"])
    def add_user(body: NewUser, conn: Conn, who: Who):
        try:
            return conn.execute(
                """INSERT INTO users (firm_id, email, name, role, password_hash) VALUES (%s, %s, %s, %s, %s)
                   RETURNING id, name, email, role, active""",
                (who.firm_id, body.email.lower(), body.name, body.role, hash_password(body.password)),
            ).fetchone()
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "Someone in your firm already uses this email.") from None

    @app.patch("/api/users/{user_id}", tags=["people"])
    def set_active(user_id: UUID, body: UserPatch, conn: Conn):
        return found(
            conn.execute(
                "UPDATE users SET active = %s WHERE id = %s RETURNING id, name, email, role, active",
                (body.active, user_id),
            ).fetchone(),
            "user",
        )

    # Clients -----------------------------------------------------------------------------------------

    @app.get("/api/clients", tags=["clients"])
    def clients(conn: Conn):
        return store.list_clients(conn)

    @app.post("/api/clients", status_code=201, tags=["clients"])
    def add_client(body: NewClient, conn: Conn, who: Who):
        try:
            return conn.execute(
                "INSERT INTO clients (firm_id, name, gstin) VALUES (%s, %s, %s) RETURNING id, name, gstin",
                (who.firm_id, body.name, body.gstin),
            ).fetchone()
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "Your firm already has a client with this GSTIN.") from None

    @app.put("/api/clients/{client_id}/staff/{user_id}", status_code=204, tags=["clients"])
    def assign(client_id: UUID, user_id: UUID, conn: Conn, who: Who):
        try:
            conn.execute(
                "INSERT INTO client_staff (firm_id, client_id, user_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (who.firm_id, client_id, user_id),
            )
        except psycopg.errors.ForeignKeyViolation:
            raise HTTPException(404, "No such client or user.") from None

    @app.delete("/api/clients/{client_id}/staff/{user_id}", status_code=204, tags=["clients"])
    def unassign(client_id: UUID, user_id: UUID, conn: Conn):
        conn.execute("DELETE FROM client_staff WHERE client_id = %s AND user_id = %s", (client_id, user_id))

    # Files -------------------------------------------------------------------------------------------

    @app.get("/api/clients/{client_id}/uploads", tags=["files"])
    def uploads(client_id: UUID, conn: Conn):
        found(store.get_client(conn, client_id), "client")
        return store.list_uploads(conn, client_id)

    @app.post("/api/clients/{client_id}/uploads", status_code=201, tags=["files"])
    def upload(
        client_id: UUID, conn: Conn, who: Who, file: UploadFile,
        source: Annotated[Literal["books", "portal"], Form()], period: Annotated[str, Form(pattern=PERIOD)],
    ):  # fmt: skip
        client = found(store.get_client(conn, client_id), "client")
        limit = settings.max_upload_mb * 1024 * 1024
        content = file.file.read(limit + 1)
        if len(content) > limit:
            raise HTTPException(413, f"The file is larger than {settings.max_upload_mb} MB.")
        if not parsing.acquire(timeout=10):
            raise HTTPException(503, "The server is busy reading other files. Try again in a minute.")
        try:
            if source == "portal":
                parsed = parse_gstr2b(content, client["gstin"], period)
            else:
                parsed = parse_purchase_register(content, file.filename or "", period)
        except FileError as e:
            raise HTTPException(422, str(e)) from e
        finally:
            parsing.release()
        digest = hashlib.sha256(content).hexdigest()
        return store.save_upload(
            conn, who, client_id, source, period, file.filename or source, digest, parsed.docs, parsed.warnings
        )

    # Runs --------------------------------------------------------------------------------------------

    @app.post("/api/clients/{client_id}/runs", status_code=202, tags=["runs"])
    def start_run(client_id: UUID, body: NewRun, conn: Conn, who: Who):
        found(store.get_client(conn, client_id), "client")
        if store.open_run_count(conn) >= MAX_OPEN_RUNS:
            raise HTTPException(429, "Too many runs are waiting. Try again when some have finished.")
        return store.create_run(conn, who, client_id, body.period, body.tolerance)

    @app.get("/api/runs/{run_id}", tags=["runs"])
    def run(run_id: UUID, conn: Conn):
        return found(store.get_run(conn, run_id), "run")

    @app.get("/api/runs/{run_id}/items", tags=["runs"])
    def items(
        run_id: UUID, conn: Conn, bucket: str | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100, offset: Annotated[int, Query(ge=0)] = 0,
    ):  # fmt: skip
        found(store.get_run(conn, run_id), "run")
        if bucket and bucket not in BUCKETS:
            raise HTTPException(422, f"bucket must be one of {', '.join(BUCKETS)}")
        return store.run_items(conn, run_id, bucket, limit, offset)

    @app.get("/api/runs/{run_id}/chase", tags=["runs"])
    def chase(run_id: UUID, conn: Conn):
        """Suppliers to contact, largest credit first, each with a message ready to send."""
        r = found(store.get_run(conn, run_id), "run")
        client = store.get_client(conn, r["client_id"])
        return chase_list(store.run_items(conn, run_id, "chase"), client["name"], client["gstin"])

    @app.get("/api/runs/{run_id}/working-paper.xlsx", tags=["runs"])
    def export(run_id: UUID, conn: Conn):
        r = found(store.get_run(conn, run_id), "run")
        if r["status"] != "done":
            raise HTTPException(409, "This run has not finished.")
        client = store.get_client(conn, r["client_id"])
        return Response(
            working_paper(client, r, store.run_items(conn, run_id)),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{client["gstin"]}-{r["period"]}.xlsx"'},
        )

    @app.post("/api/runs/{run_id}/decisions", status_code=201, tags=["runs"])
    def decide(run_id: UUID, body: NewDecision, conn: Conn, who: Who):
        """Record that a suggested pair is, or is not, the same document. The next run applies it."""
        r = found(store.get_run(conn, run_id), "run")
        item = found(
            conn.execute(
                "SELECT books, portal FROM run_items WHERE id = %s AND run_id = %s", (body.item_id, run_id)
            ).fetchone(),
            "item",
        )
        if not (item["books"] and item["portal"]):
            raise HTTPException(422, "This item has only one document, so there is no pair to decide on.")
        return store.add_decision(conn, who, r["client_id"], r["period"], item, body.verdict, body.note)

    app.mount("/", StaticFiles(directory=str(resources.files("milaan") / "static"), html=True))
    return app
