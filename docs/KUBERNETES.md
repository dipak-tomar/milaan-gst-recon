# Running on Kubernetes

Plain manifests with Kustomize overlays, so `kubectl` is the only tool needed.

```
deploy/k8s/base                  API, worker, migration Job, Service, disruption budget, network policies
deploy/k8s/overlays/local        + namespace and a single Postgres pod, for kind
deploy/k8s/overlays/production   + Ingress, autoscaler, egress to a managed database
deploy/k8s/create-firm.yaml      Job that adds a firm
```

## Try it

Needs Docker, [kind](https://kind.sigs.k8s.io) and uv. It uses its own kubeconfig, so your current context is
left alone.

```bash
make k8s-e2e                     # create a cluster, deploy, test, delete it
KEEP=1 ./scripts/k8s_e2e.sh      # keep the cluster to look around
```

## Secrets

Not in the repository. Each workload gets only its own:

| Secret | Keys | Used by |
|---|---|---|
| `milaan-migrate` | `MILAAN_ADMIN_DATABASE_URL`, `MILAAN_API_DB_PASSWORD`, `MILAAN_WORKER_DB_PASSWORD` | migration and create-firm Jobs |
| `milaan-api` | `MILAAN_DATABASE_URL` (as `milaan_api`), `MILAAN_JWT_SECRET` | API |
| `milaan-new-partner` | `MILAAN_PARTNER_PASSWORD` | create-firm Job; delete it afterwards |
| `milaan-worker` | `MILAAN_DATABASE_URL` (as `milaan_worker`) | worker |

`scripts/k8s_e2e.sh` shows the commands. The admin role needs `CREATEROLE` and ownership of the database, not
superuser; the test suite runs its migrations that way.

## Deploying

```bash
make k8s-apply OVERLAY=production
```

The migration Job and the Deployments are applied together. New pods stay unready until the schema is current, and
`maxUnavailable: 0` keeps the old ones serving until then. A migration must therefore work with the previous version
of the code as well.

Add a firm:

```bash
kubectl create secret generic milaan-new-partner -n milaan --from-literal=MILAAN_PARTNER_PASSWORD="$(openssl rand -base64 18)"
sed -e 's/FIRM_CODE/mehta-co/' -e 's/FIRM_NAME/Mehta \& Co/' -e 's/PARTNER_NAME/Asha Mehta/' \
    -e 's/PARTNER_EMAIL/asha@example.com/' deploy/k8s/create-firm.yaml | kubectl create -n milaan -f -
```

The password is never an argument and never printed, so it stays out of pod specs and logs. Pass it to the partner,
then delete the Secret. Change the image name in that file for a real registry.

## Choices

- **Readiness checks the database, liveness does not.** Restarting the API does not repair Postgres.
- **Readiness refuses a role that can bypass row-level security.**
- **The worker's liveness probe** checks a file that its loop touches. A stuck loop is restarted, and the run it
  held is picked up by another worker when the lease expires.
- **No CPU limits**, only requests. Memory has both.
- **Network policies** deny everything, then allow DNS, ingress controller to API, and app to Postgres.
- **The namespace enforces the `restricted` Pod Security profile.**
- **The autoscaler covers the API only.** Workers should scale on queue depth, which needs something like KEDA.

## Not tested

- The production overlay was checked by a cluster with a server-side dry run. It has not been deployed: no Ingress
  controller, TLS certificate, autoscaling or managed database was exercised.
- Everything ran on a single-node kind cluster.
- There is one Postgres pod in the local overlay, with no replica or backup.
