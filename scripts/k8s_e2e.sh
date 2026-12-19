#!/usr/bin/env bash
# Deploy to a throwaway kind cluster and check that the deployment behaves as the docs say.
# Uses its own kubeconfig, so it never touches your current context. KEEP=1 leaves the cluster running.
set -euo pipefail
cd "$(dirname "$0")/.."
cluster=milaan-e2e
work=$(mktemp -d)
export KUBECONFIG="$work/kubeconfig"
forward=""
cleanup() {
  code=$?
  [ -n "$forward" ] && kill "$forward" 2>/dev/null
  if [ $code -ne 0 ]; then
    kubectl -n milaan get pods,jobs 2>/dev/null || true
    kubectl -n milaan logs -l app.kubernetes.io/part-of=milaan --tail=30 --prefix 2>/dev/null || true
  fi
  if [ -z "${KEEP:-}" ]; then kind delete cluster --name $cluster 2>/dev/null; rm -rf "$work"; else echo "KUBECONFIG=$KUBECONFIG"; fi
  exit $code
}
trap cleanup EXIT
say() { printf '\n== %s\n' "$*"; }
k() { kubectl -n milaan "$@"; }
pass() { echo "  ok  $*"; }
fail() { echo "  BAD $*"; exit 1; }

say "Build the image and start a cluster"
docker build -q -t milaan:local . >/dev/null
kind create cluster --name $cluster --wait 120s 2>&1 | grep -E 'Ready|Creating cluster'
docker pull -q postgres:17-alpine >/dev/null
# One platform only: kind cannot import an archive that lists layers for platforms that were never pulled.
docker save --platform "linux/$(docker version --format '{{.Server.Arch}}')" milaan:local postgres:17-alpine -o "$work/images.tar"
kind load image-archive "$work/images.tar" --name $cluster
kubectl version | grep Server

say "Create secrets with random values, then apply the local overlay"
kubectl apply -f deploy/k8s/overlays/local/namespace.yaml
admin=$(openssl rand -hex 16) api=$(openssl rand -hex 16) worker=$(openssl rand -hex 16)
k create secret generic milaan-postgres --from-literal=password="$admin"
k create secret generic milaan-migrate \
  --from-literal=MILAAN_ADMIN_DATABASE_URL="postgresql://postgres:$admin@postgres:5432/milaan" \
  --from-literal=MILAAN_API_DB_PASSWORD="$api" --from-literal=MILAAN_WORKER_DB_PASSWORD="$worker"
k create secret generic milaan-api --from-literal=MILAAN_JWT_SECRET="$(openssl rand -hex 32)" \
  --from-literal=MILAAN_DATABASE_URL="postgresql://milaan_api:$api@postgres:5432/milaan"
k create secret generic milaan-worker \
  --from-literal=MILAAN_DATABASE_URL="postgresql://milaan_worker:$worker@postgres:5432/milaan"
kubectl apply -k deploy/k8s/overlays/local | sed 's/^/  /'
k rollout status statefulset/postgres --timeout=180s
k wait --for=condition=complete job/milaan-migrate --timeout=180s
k rollout status deployment/milaan-api --timeout=180s
k rollout status deployment/milaan-worker --timeout=180s
k get pods

say "Add two firms and run the demo through the Service"
password=$(openssl rand -hex 12)
k create secret generic milaan-new-partner --from-literal=MILAAN_PARTNER_PASSWORD="$password"
for who in a b; do
  sed -e "s/FIRM_CODE/demo-$who/" -e "s/FIRM_NAME/Demo Firm $who/" -e 's/PARTNER_NAME/Demo Partner/' \
    -e 's/PARTNER_EMAIL/partner@example.com/' deploy/k8s/create-firm.yaml | k create -f - -o name
done
k wait --for=condition=complete job -l '!app.kubernetes.io/part-of' --timeout=120s
k logs -l app=milaan-create-firm | grep -q "$password" && fail "password in the job log"
k delete secret milaan-new-partner >/dev/null
port=18080
k port-forward service/milaan-api $port:80 >"$work/forward.log" 2>&1 &
forward=$!
curl -fsS --retry 30 --retry-delay 1 --retry-connrefused "http://127.0.0.1:$port/readyz" && echo
uv run milaan demo-files "$work/files"
uv run python scripts/demo.py "http://127.0.0.1:$port" "$work/files" "demo-a:$password" "demo-b:$password"

say "Runs wait while no worker is up, and finish when one returns"
token=$(curl -fsS "http://127.0.0.1:$port/api/login" -H 'content-type: application/json' \
  -d "{\"firm\":\"demo-a\",\"email\":\"partner@example.com\",\"password\":\"$password\"}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
call() { curl -fsS -H "Authorization: Bearer $token" -H 'content-type: application/json' "http://127.0.0.1:$port/api$1" "${@:2}"; }
field() { python3 -c "import json,sys; d=json.load(sys.stdin); print((d[0] if isinstance(d, list) else d)['$1'])"; }
k scale deployment/milaan-worker --replicas=0 >/dev/null
k wait --for=delete pod -l app=milaan-worker --timeout=90s >/dev/null
run=$(call "/clients/$(call /clients | field id)/runs" -d '{"period":"2026-11"}' | field id)
sleep 3 # longer than the workers' 1 s poll, so a worker that was still alive would have taken it
[ "$(call "/runs/$run" | field status)" = queued ] && pass "queued with no workers" || fail "not queued"
k scale deployment/milaan-worker --replicas=2 >/dev/null
for _ in $(seq 60); do status=$(call "/runs/$run" | field status); [ "$status" = done ] && break; sleep 1; done
[ "$status" = done ] && pass "done after the workers came back" || fail "still $status"

say "Network policy: only pods labelled as database users can reach Postgres"
probe() { # name, labels
  k run "$1" --image=milaan:local --restart=Never --labels="$2" --overrides='{"spec":{"automountServiceAccountToken":false,
    "securityContext":{"runAsNonRoot":true,"runAsUser":10001,"seccompProfile":{"type":"RuntimeDefault"}},
    "containers":[{"name":"probe","image":"milaan:local","command":["python","-c",
    "import socket\ntry:\n    socket.create_connection((\"postgres\", 5432), 4); print(\"connected\")\nexcept TimeoutError: print(\"blocked\")"],
    "securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}}}]}}' >/dev/null
  k wait --for=jsonpath='{.status.phase}'=Succeeded "pod/$1" --timeout=60s >/dev/null
  k logs "$1"
}
[ "$(probe outsider app=outsider)" = blocked ] && pass "unlabelled pod is blocked" || fail "unlabelled pod got through"
[ "$(probe insider app=insider,milaan.dev/database=yes)" = connected ] && pass "labelled pod connects" || fail "labelled pod is blocked"

say "Pod security: the namespace rejects a privileged pod"
if k run root --image=milaan:local --privileged 2>"$work/psa"; then fail "privileged pod was admitted"; fi
grep -q 'violates PodSecurity "restricted' "$work/psa" && pass "rejected by the restricted profile" || fail "$(cat "$work/psa")"

say "An API given the admin connection string never receives traffic"
k set env deployment/milaan-api MILAAN_DATABASE_URL="postgresql://postgres:$admin@postgres:5432/milaan" >/dev/null
if k rollout status deployment/milaan-api --timeout=40s >/dev/null 2>&1; then fail "unsafe rollout completed"; fi
bad=$(k get pods -l app=milaan-api -o jsonpath='{range .items[?(@.status.containerStatuses[0].ready==false)]}{.metadata.name}{end}')
k exec "$bad" -- python -c 'import urllib.request, urllib.error
try: urllib.request.urlopen("http://127.0.0.1:8000/readyz")
except urllib.error.HTTPError as e: print("     ", e.code, e.read().decode())'
[ "$(k get deployment milaan-api -o jsonpath='{.status.availableReplicas}')" -ge 2 ] && pass "new pod not ready, both old pods still serving" || fail "lost capacity"
k rollout undo deployment/milaan-api >/dev/null
k rollout status deployment/milaan-api --timeout=90s

say "The API server accepts the production overlay (dry run, nothing is created)"
kubectl delete job milaan-migrate -n milaan >/dev/null
kubectl apply -k deploy/k8s/overlays/production --dry-run=server | sed 's/^/  /'

say "All cluster checks passed"
