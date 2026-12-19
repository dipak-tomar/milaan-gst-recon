# Milaan

Monthly GSTR-2B reconciliation for chartered accountant firms in India. *Milaan* (मिलान) is the everyday Hindi word
for tallying two sets of books.

Upload a client's purchase register and the GSTR-2B file from the GST portal. Milaan says which input tax credit
can be claimed this month, which invoices need a person to look, which suppliers to chase with a message ready to
send, and which credit has run out of time. Every answer comes with its reason.

One server holds many firms and each firm's many clients. **Postgres row-level security keeps them apart**, and the
whole thing **runs on Kubernetes** under a locked-down profile.

![The review screen: book entries on the left, GSTR-2B on the right, with the reason each pair needs a decision](docs/review.png)

## The problem

A business in India can take credit for the GST it pays on purchases only if the supplier has reported the same
invoice to the government. [Section 16(2)(aa)](https://cleartax.in/s/gst-section-162aa-avail-itc) of the CGST Act
makes that a condition, and the portal publishes each month's list, GSTR-2B, on the
[14th](https://tutorial.gst.gov.in/userguide/returns/FAQ_gstr2b.htm). The monthly return is due on the 20th.

So in those six days an accountant takes every client's purchase register and finds each invoice in GSTR-2B. The
two lists never agree:

- the supplier's `INV/2026-27/0042` was typed as `inv 42`
- the bill was booked under the supplier's Delhi registration, but reported from Mumbai
- one digit of the GSTIN is wrong, or the tax is off by ₹180, or IGST was entered as CGST and SGST
- the supplier filed late, so September's invoice turns up in October's list
- the same bill was booked twice

Claim too much and the client owes it back with interest. Miss one and the client loses the money: credit
[lapses on 30 November](https://cbic-gst.gov.in/pdf/circular-237-31-2024-GST.pdf) after the financial year ends.

**Who it is for:** a firm of a few partners and some articled staff doing this for dozens of clients, mostly in Excel.

### What already exists

Milaan is not the first tool for this job.

| | Good at | Where it falls short for such a firm |
|---|---|---|
| Excel and VLOOKUP | free, familiar | matches only identical numbers; nothing carries over from month to month |
| [GSTN Matching Offline Tool](https://tutorial.gst.gov.in/downloads/matchingtool.pdf) | free, official, has tolerance and approximate matching | a desktop program; the register must be in its own template; no shared work or access control |
| Commercial GST suites | wide coverage, filing | paid; not something you can host or inspect |
| [India Compliance](https://github.com/resilient-tech/india-compliance) | open source, thorough | needs ERPNext as the client's accounting system |

What Milaan adds is the combination: it reads the export the firm already has, carries open invoices forward, explains
each match, remembers decisions, and gives each staff member only the clients assigned to them.

## Try it

Needs Docker and [uv](https://docs.astral.sh/uv/). No API keys, no network services.

```bash
make demo     # starts everything, adds two invented firms, walks through three months
```

It prints a sign-in for http://127.0.0.1:8080. The full output of a real run is in
[docs/demo-output.txt](docs/demo-output.txt); part of it:

```
Saptagiri Kitchenware, November 2026 return
  chase           11   ₹    328,912.29
  claim          107   ₹  2,526,004.01
  lapsed           1   ₹      6,570.00
  review          41   ₹  1,178,673.48
  blocked          3   ₹     64,601.79
  duplicate        3   ₹    223,240.87
  not_in_books    10   ₹    246,168.64

The other firm tries this firm's ids
  ok  read the run: 404
  ok  download the working paper: 404
  ok  start a run: 404
```

Or with curl, against the running server:

```bash
API=http://127.0.0.1:8080/api
TOKEN=$(curl -s $API/login -H 'content-type: application/json' \
  -d '{"firm":"<code>","email":"partner@example.com","password":"<password>"}' | jq -r .token)
AUTH="Authorization: Bearer $TOKEN"
CLIENT=$(curl -s $API/clients -H "$AUTH" | jq -r '.[0].id')

curl -s $API/clients/$CLIENT/uploads -H "$AUTH" -F source=books -F period=2026-11 -F file=@register.csv
curl -s $API/clients/$CLIENT/uploads -H "$AUTH" -F source=portal -F period=2026-11 -F file=@gstr2b.json
RUN=$(curl -s $API/clients/$CLIENT/runs -H "$AUTH" -H 'content-type: application/json' -d '{"period":"2026-11"}' | jq -r .id)
until [ "$(curl -s $API/runs/$RUN -H "$AUTH" | jq -r .status)" = done ]; do sleep 0.5; done
curl -s "$API/runs/$RUN/items?bucket=review" -H "$AUTH" | jq '.[0].reasons'
curl -s  $API/runs/$RUN/chase -H "$AUTH" | jq -r '.[0].message'
curl -sOJ $API/runs/$RUN/working-paper.xlsx -H "$AUTH"
```

Interactive API docs are at `/docs`.

## How it fits together

```mermaid
flowchart LR
  browser[Browser] --> api
  subgraph k8s[Kubernetes namespace, restricted profile, deny-all network]
    api["API + screen<br/>FastAPI, 2+ pods"]
    worker["Worker<br/>matching engine, 2 pods"]
    migrate["Migration Job"]
  end
  subgraph pg[Postgres]
    rls{{"Row-level security<br/>firm, then client"}}
    data[("documents, runs,<br/>results, decisions")]
    rls --- data
  end
  api -- "milaan_api<br/>firm + user set per transaction" --> rls
  worker -- "milaan_worker<br/>acts as the person who asked" --> rls
  migrate -- "admin, the only holder" --> pg
```

| Path | What is there |
|---|---|
| `src/milaan/engine.py` | matching: pure functions, no database |
| `src/milaan/parsers.py` | GSTR-2B JSON, and CSV or Excel registers with their varied headings |
| `src/milaan/migrations/` | roles, tables, policies |
| `src/milaan/db.py` | the tenant transaction, migrations, the unsafe-role check |
| `src/milaan/worker.py` | takes runs from the Postgres queue |
| `src/milaan/api.py`, `static/` | HTTP API and the screen (plain JavaScript, no build) |
| `deploy/k8s/` | Kustomize base and overlays |
| `eval/` | how well the matching works, and how that was measured |

## Tenant isolation

Firms are competitors, and a purchase ledger shows who a business buys from and at what price.

- The app connects as roles that do not own the tables and cannot bypass policies. The tables force RLS on their
  owner too.
- Partners see their firm's clients. Staff see only the clients assigned to them. Both rules are policies in
  Postgres, not checks in Python.
- The role is read from the database on each query, so deactivating someone works at once, whatever their token says.
- The worker has no all-seeing account. It processes each run as the person who asked for it.
- `/readyz` fails if the app is given an admin connection string, so Kubernetes never sends that pod traffic.
- Composite foreign keys and per-firm unique keys close the two holes that RLS leaves open.

[docs/ISOLATION.md](docs/ISOLATION.md) explains the design, what it does not protect against, and the sabotage runs
used to check that the isolation tests can fail.

## Matching

Documents are grouped by supplier PAN, a short list of candidates comes from indexes on the number and on date and
tax, each pair is scored, and the best are taken one to one. Only a narrow set is claimed without a person: same
GSTIN, same financial year, every tax head within tolerance, and the same number once its formatting is ignored. A
near-tie always goes to a person.

On synthetic data with known answers (20 data sets, 18,694 true pairs, seeds not used while tuning):

| | Precision | Recall |
|---|---|---|
| VLOOKUP on GSTIN + number | 0.985 | 0.754 |
| Milaan, claimed unattended | 0.9998 (4 wrong of 16,341) | 0.874 |
| Milaan, claimed or shown to a person | | 0.995 |

**These numbers come from invented data whose mistakes were written by the author of the engine.** They are not a
forecast for real books. [eval/RESULTS.md](eval/RESULTS.md) has the breakdown by kind of mistake, including where it
does worst: 69 of 414 invoices with two mistakes at once were missed. About 50,000 invoices against 48,000 took a
median of 3.6 seconds on a laptop that was busy with other work (range 3.4 to 10.8).

There is no language model here. A claim on a tax return has to be explained and repeated, and rules with stated
reasons do that better.

## Tests

```bash
make test           # 149 tests against a real Postgres in Docker
make sabotage       # breaks isolation seven ways in a copy and checks that the tests notice
make lint
make k8s-validate   # schemas only, no cluster
make k8s-e2e        # creates a kind cluster, deploys, checks, deletes it
make eval
```

Last run on 19 December 2026, on macOS (Apple silicon), Docker 29.6, Postgres 17:

| Check | Result |
|---|---|
| `make test` | 149 passed |
| `make sabotage` | all 7 noticed |
| `make k8s-validate` | 30 resources valid, 0 invalid (kubeconform, strict, Kubernetes 1.36 schemas) |
| `make k8s-e2e` | passed on a single-node kind cluster, Kubernetes 1.37 |

The tests run migrations as a role that is not a superuser, as on managed Postgres. The cluster run checks that:

- the demo above works through the Service
- runs wait when all workers are gone, and finish when they return
- a pod without the right label cannot reach Postgres
- the namespace refuses a privileged pod
- an API given the admin connection string never becomes ready, while the old pods keep serving

The CI workflow in `.github/workflows` covers the same checks, but **it has never run on GitHub**: jobs do not start on
this account at the moment, so it is set to manual. The results above are from local runs.

## Kubernetes

```bash
make k8s-apply OVERLAY=local        # or production, after editing it
```

Two Deployments, a migration Job, Service, disruption budget and network policies, plus Ingress and an autoscaler in
the production overlay. All containers run as a non-root user with a read-only filesystem and no capabilities.
[docs/KUBERNETES.md](docs/KUBERNETES.md) covers secrets, deploying, the reasons behind the choices, and what was not
tested. In particular, the production overlay has only been through a server-side dry run.

## Limits

- **Not used by a real firm yet, and not tax advice.** The GSTR-2B reader follows the portal's field names as
  documented by the India Compliance project's test data. It has not been tried on a file from a live account.
- Amended invoices (`b2ba`), imports and ISD credit are not read. The upload says so when a file has them.
- The deadline is 30 November. If the annual return is filed earlier, the real deadline is earlier too.
- Filing dates assume monthly filers, not the quarterly scheme.
- It suggests what to do in the portal's Invoice Management System but does not connect to it.
- Sign-in is a password and an eight-hour token. There is no rate limit, second factor or password reset.
- If someone loses access to a client while their run is queued, the run stays "running" until its retries are used up.

## Licence

[MIT](LICENSE). All companies, GSTINs and amounts in this repository are invented.
