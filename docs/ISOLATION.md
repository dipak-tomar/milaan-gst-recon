# How tenant isolation works

A chartered accountant firm holds its clients' purchase ledgers: who they buy from, how much and at what price.
Two firms on the same server may be competitors, and so may two clients of one firm. A leak here is a breach of
professional confidentiality, so "every query remembers its WHERE clause" is not good enough. Postgres decides
which rows exist for each request, and the application has no way to ask for more.

## Two levels

| Who | Sees |
|---|---|
| Partner | every client of their own firm |
| Staff | only the clients assigned to them |
| Deactivated user, even with a valid token | nothing |
| A query with no tenant set | nothing |

One policy on `clients` expresses this. Uploads, documents, runs, results and decisions all use
`client_id IN (SELECT id FROM clients)`, and that subquery is filtered by the `clients` policy. The rule is
written once ([002_row_level_security.sql](../src/milaan/migrations/002_row_level_security.sql)).

## A request, step by step

1. The token says who is calling: user id and firm id. It does not say what they may do.
2. `db.tenant()` opens a transaction and sets `app.firm_id` and `app.user_id` with `set_config(..., true)`. The
   `true` makes them end with the transaction, so a pooled connection goes back with no tenant on it.
3. Policies compare each row with those settings. The role comes from the `users` table inside the policy, so a
   demotion or deactivation applies to the next query. An inactive caller sees no rows in any table, and the API
   answers 401.
4. A row of another firm is simply not there. The API answers 404, the same as for an id that never existed.

## Things that are easy to get wrong

**The table owner skips RLS.** Tables use `FORCE ROW LEVEL SECURITY`, and the app does not connect as the owner.
`/readyz` fails if the process is connected as a superuser, a `BYPASSRLS` role or the owner, so a pasted admin
connection string never takes traffic.

**Foreign keys skip RLS.** Postgres checks them without applying policies, so `REFERENCES clients (id)` would let
one firm attach a row to another firm's client. Every tenant foreign key here is composite: `(firm_id, client_id)`.

**Unique constraints leak.** With `UNIQUE (gstin)`, adding a client that another firm already has would fail, and
the error would say so. Every unique key includes `firm_id`. That is also why sign-in asks for a firm code.

**A new table has no policy.** `tests/test_schema.py` reads the catalog, not a list of names, so a table added
later without forced RLS and a policy fails the build.

**`COPY` does not work with RLS.** Postgres refuses `COPY FROM` on these tables. Uploads are sent as one JSON
value and inserted with `jsonb_populate_recordset`.

**Policies can be slow.** Function calls are wrapped as `(SELECT app_firm_id())`, so Postgres evaluates them once
per query and not once per row.

**A policy on `users` cannot read `users`.** It would recurse. `app_role()` is therefore a `SECURITY DEFINER`
function: it takes no arguments and returns only the caller's own role. The first version skipped this check on
`firms`, `users` and `client_staff`, so a deactivated user with a live token could still list colleagues;
[003_active_callers_only.sql](../src/milaan/migrations/003_active_callers_only.sql) closed that.

## The two places that look across tenants

| Function | Why | What it can see |
|---|---|---|
| `login_lookup(firm code, email)` | at sign-in the tenant is not known yet | firm code; user id, email, password hash |
| `claim_run()` | the queue holds every firm's runs | run ids, status and times, never client data |

Each is a `SECURITY DEFINER` function owned by its own role, with column-level grants on just those fields. Only
the API may call the first and only the worker the second.

After claiming a run, the worker opens an ordinary tenant transaction **as the person who asked for it**. There is
no system user that sees everything. If that person has lost the client in the meantime, the run reads nothing.

## What this does not protect against

- **Arbitrary SQL as the app role.** The tenant is a session setting, so someone who can run any SQL they like
  through the API's connection can set it to another firm. RLS here guards against wrong queries, not against SQL
  injection. All queries are parameterised for that reason.
- **The operator.** Whoever holds the admin connection string can read everything.
- **Backups and data migrations.** `FORCE` applies to the owner, so `pg_dump` as the owner would miss rows. Use a
  separate `BYPASSRLS` role for backups, and expect a migration that rewrites rows to need one too.
- **Timing.** A busy firm can make the server slower for others. Runs are shared out fairly; API requests are not
  rate limited. File size, rows, candidates per invoice, documents per run and waiting runs per firm all have limits.

## Checking that the tests can fail

Passing tests prove little until they have been seen to fail. `make sabotage` breaks one thing at a time in a copy of
the repository and fails if the tests do not notice. Result on 19 December 2026:

| Sabotage | Tests that failed |
|---|---|
| RLS disabled on `documents` | 7 |
| `runs` no longer forced on the owner | 2 |
| New table without a policy | 1 |
| `decisions` policy checks the firm but not the client | 2 |
| `users` readable without an active caller | 2 |
| `client_staff` foreign key without `firm_id` | 3 |
| Tenant set for the session, not the transaction | 10 |
