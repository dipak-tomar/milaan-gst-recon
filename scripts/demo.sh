#!/usr/bin/env bash
# Start the stack with docker compose, add two invented firms and walk through the product.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose up -d --build --wait db >/dev/null
docker compose up -d api worker
url="http://127.0.0.1:${MILAAN_API_PORT:-8080}"
for _ in $(seq 60); do curl -fs "$url/readyz" >/dev/null && break; sleep 1; done
curl -fsS "$url/readyz"; echo

tag=$(date +%H%M%S)
password=$(openssl rand -hex 12)
for who in a b; do
  docker compose run --rm -e MILAAN_PARTNER_PASSWORD="$password" migrate create-firm --code "demo-$who-$tag" --name "Demo Firm $who" \
    --partner "Demo Partner" --email partner@example.com
done
uv run milaan demo-files demo-output
uv run python scripts/demo.py "$url" demo-output "demo-a-$tag:$password" "demo-b-$tag:$password"
echo
echo "Open $url and sign in with firm code demo-a-$tag, partner@example.com, password $password"
