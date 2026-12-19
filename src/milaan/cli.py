import argparse
import logging
import random
import secrets
import sys
from pathlib import Path
from uuid import UUID, uuid4

import psycopg

from . import db, synth
from .config import Settings
from .engine import Doc
from .security import hash_password

PERIODS = ["2026-09", "2026-10", "2026-11"]


def create_firm(admin_url: str, code: str, name: str, email: str, partner: str, password: str) -> UUID:
    """Add a firm and its first partner. Runs as the table owner, which RLS still confines to this one firm."""
    firm_id = uuid4()
    with psycopg.connect(admin_url) as conn:
        conn.execute("SET ROLE milaan_owner")
        conn.execute("SET search_path = milaan")
        conn.execute("SELECT set_config('app.firm_id', %s, true)", (str(firm_id),))
        conn.execute("INSERT INTO firms (id, code, name) VALUES (%s, %s, %s)", (firm_id, code, name))
        conn.execute(
            "INSERT INTO users (firm_id, email, name, role, password_hash) VALUES (%s, %s, %s, 'partner', %s)",
            (firm_id, email.lower(), partner, hash_password(password)),
        )
    return firm_id


def write_demo_files(folder: Path) -> None:
    """Two invented clients of two invented firms, three months each, in the formats the app reads."""
    folder.mkdir(parents=True, exist_ok=True)
    for seed, name in ((11, "Saptagiri Kitchenware"), (12, "Meghna Auto Parts")):
        gstin = synth.make_gstin(random.Random(seed), "27")  # noqa: S311
        cases = synth.make_cases(seed, 360, PERIODS, suppliers=24)
        if seed == 11:
            # One bill from the previous financial year that the supplier never reported.
            old = next(c.books for c in cases if c.kind == "unreported")
            fields = {k: getattr(old, k) for k in old.__dataclass_fields__}
            fields |= {"number": "OLD/1187", "date": old.date.replace(month=2, day=17), "period": PERIODS[0]}
            cases.append(synth.Case("unreported", Doc(**fields), None))
        slug = name.lower().replace(" ", "-")
        for period in PERIODS:
            books = [c.books for c in cases if c.books and c.books.period == period]
            portal = [c.portal for c in cases if c.portal and c.portal.period == period]
            (folder / f"{slug}-{period}-register.csv").write_bytes(synth.register_csv(books, name, period))
            (folder / f"{slug}-{period}-gstr2b.json").write_bytes(synth.gstr2b_json(portal, gstin, period))
        (folder / f"{slug}.gstin").write_text(gstin)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(prog="milaan")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create roles and tables, apply pending migrations")
    serve = commands.add_parser("serve", help="run the web API and the screen")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    commands.add_parser("worker", help="process queued runs")
    firm = commands.add_parser("create-firm", help="add a firm and its first partner")
    for option in ("code", "name", "email", "partner"):
        firm.add_argument(f"--{option}", required=True)
    files = commands.add_parser("demo-files", help="write synthetic GSTR-2B and purchase register files")
    files.add_argument("folder", type=Path)
    args = parser.parse_args()
    settings = Settings()

    if args.command == "migrate":
        if not (settings.api_db_password and settings.worker_db_password):
            parser.error("set MILAAN_API_DB_PASSWORD and MILAAN_WORKER_DB_PASSWORD")
        applied = db.migrate(settings.admin_database_url, settings.api_db_password, settings.worker_db_password)
        print("applied:", ", ".join(applied) or "nothing, already up to date")
    elif args.command == "serve":
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(settings), host=args.host, port=args.port, timeout_graceful_shutdown=20)
    elif args.command == "worker":
        from .worker import main as work

        work(settings)
    elif args.command == "create-firm":
        # Not an option: arguments show up in process lists and pod specs. Not printed unless a person is
        # watching: anything a Job prints ends up in the cluster's logs.
        password = settings.partner_password
        generated = not password
        if generated:
            if not sys.stdout.isatty():
                parser.error("set MILAAN_PARTNER_PASSWORD")
            password = secrets.token_urlsafe(15)
        if len(password) < 12:
            parser.error("the password must be at least 12 characters")
        firm_id = create_firm(settings.admin_database_url, args.code, args.name, args.email, args.partner, password)
        print(f"firm {args.code} ({firm_id}); partner {args.email}" + (f", password {password}" if generated else ""))
    elif args.command == "demo-files":
        write_demo_files(args.folder)
        print(f"wrote synthetic files to {args.folder}")


if __name__ == "__main__":
    main()
