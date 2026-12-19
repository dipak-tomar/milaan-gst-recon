#!/usr/bin/env bash
# Break tenant isolation on purpose, one way at a time, and check that the tests notice.
# Works on a copy of the repository with its own Postgres. Fails if any sabotage goes unnoticed.
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
name=milaan-sabotage
trap 'docker rm -f $name >/dev/null 2>&1; rm -rf "$work"' EXIT
docker run -d --rm --name $name -e POSTGRES_PASSWORD=local-admin -p 127.0.0.1:55433:5432 postgres:17-alpine >/dev/null
until docker exec $name pg_isready -q -h 127.0.0.1 -U postgres; do sleep 0.5; done
export MILAAN_TEST_SERVER=postgresql://postgres:local-admin@127.0.0.1:55433/postgres

try() { # expected outcome, description, SQL to add as a last migration (or "-"), sed edit to db.py
  rm -rf "$work/copy"
  mkdir "$work/copy"
  cp -R "$repo/src" "$repo/tests" "$repo/pyproject.toml" "$work/copy"
  cd "$work/copy"
  [ "$3" = - ] || printf 'SET ROLE milaan_owner; SET search_path = milaan;\n%s\nRESET ROLE; RESET search_path;\n' "$3" \
    >src/milaan/migrations/999_sabotage.sql
  [ -z "${4:-}" ] || sed -i.bak "$4" src/milaan/db.py
  if PYTHONPATH=src "$repo/.venv/bin/python" -m pytest -p no:cacheprovider tests/test_schema.py tests/test_isolation.py \
    tests/test_app.py >"$work/log" 2>&1; then outcome=pass; else outcome=fail; fi
  printf '%-58s %s\n' "$2" "$(tail -1 "$work/log")"
  [ "$outcome" = "$1" ] || { echo "expected the tests to $1"; exit 1; }
}

try pass "nothing broken" -
try fail "RLS disabled on documents" "ALTER TABLE documents DISABLE ROW LEVEL SECURITY;"
try fail "runs not forced on the owner" "ALTER TABLE runs NO FORCE ROW LEVEL SECURITY;"
try fail "new table without a policy" \
  "CREATE TABLE notes (id bigint PRIMARY KEY, firm_id uuid); GRANT SELECT ON notes TO milaan_app;"
try fail "decisions policy checks the firm but not the client" \
  "ALTER POLICY client_scope ON decisions USING (firm_id = app_firm_id()) WITH CHECK (firm_id = app_firm_id());"
try fail "users readable without an active caller" \
  "ALTER POLICY tenant_read ON users USING (firm_id = app_firm_id());"
try fail "client_staff foreign key without firm_id" \
  "ALTER TABLE client_staff DROP CONSTRAINT client_staff_firm_id_client_id_fkey;
   ALTER TABLE client_staff ADD FOREIGN KEY (client_id) REFERENCES clients (id);"
try fail "tenant set for the session, not the transaction" - "s/_id', %s, true)/_id', %s, false)/g"
echo "Every sabotage was noticed."
