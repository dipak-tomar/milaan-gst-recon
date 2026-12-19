"""Walk through the product against a running server, with two invented firms. Used by `make demo` and by
the Kubernetes end-to-end script, so the same steps are checked in both places. Exits non-zero on any surprise.

    python scripts/demo.py http://127.0.0.1:8080 FILES_FOLDER FIRM_A:PASSWORD FIRM_B:PASSWORD
"""

import sys
import time
from pathlib import Path

import httpx

PERIODS = ["2026-09", "2026-10", "2026-11"]
base, folder = sys.argv[1], Path(sys.argv[2])
firms = [pair.split(":", 1) for pair in sys.argv[3:5]]
CLIENTS = [("saptagiri-kitchenware", "Saptagiri Kitchenware"), ("meghna-auto-parts", "Meghna Auto Parts")]


def login(firm: str, email: str, password: str) -> httpx.Client:
    http = httpx.Client(base_url=base, timeout=60)
    r = http.post("/api/login", json={"firm": firm, "email": email, "password": password})
    r.raise_for_status()
    http.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return http


def ok(r: httpx.Response):
    r.raise_for_status()
    return r.json() if r.content else None


def expect(label: str, got, want) -> None:
    print(f"  {'ok ' if got == want else 'BAD'} {label}: {got}")
    if got != want:
        sys.exit(1)


def reconcile(http: httpx.Client, client_id: str, period: str) -> dict:
    run = ok(http.post(f"/api/clients/{client_id}/runs", json={"period": period}))
    deadline = time.monotonic() + 90
    while True:
        run = ok(http.get(f"/api/runs/{run['id']}"))
        if run["status"] in ("done", "failed"):
            break
        if time.monotonic() > deadline:
            sys.exit(f"run still {run['status']} after 90 s")
        time.sleep(0.2)
    expect(f"{period} reconciled", run["status"], "done")
    return run


sessions, runs, client_ids = [], [], []
for (code, password), (slug, name) in zip(firms, CLIENTS, strict=True):
    print(f"\n{code}: partner signs in, adds a client, uploads three months")
    http = login(code, "partner@example.com", password)
    gstin = (folder / f"{slug}.gstin").read_text()
    client = ok(http.post("/api/clients", json={"name": name, "gstin": gstin}))
    for period in PERIODS:
        for source, suffix in (("books", "register.csv"), ("portal", "gstr2b.json")):
            path = folder / f"{slug}-{period}-{suffix}"
            with path.open("rb") as f:
                r = http.post(
                    f"/api/clients/{client['id']}/uploads", data={"source": source, "period": period}, files={"file": f}
                )
            upload = ok(r)
            print(f"  read {upload['doc_count']:>4} documents from {upload['filename']}")
    run = [reconcile(http, client["id"], p) for p in PERIODS][-1]
    sessions.append(http)
    runs.append(run)
    client_ids.append(client["id"])

ours, theirs = sessions
run = runs[0]
print(f"\n{CLIENTS[0][1]}, November 2026 return")
for bucket, s in run["summary"].items():
    print(f"  {bucket:<13}{s['count']:>5}   ₹{float(s['itc']):>14,.2f}")

print("\nOne item to review")
item = next(i for i in ok(ours.get(f"/api/runs/{run['id']}/items?bucket=review")) if i["books"] and i["portal"])
for reason in item["reasons"]:
    print(f"  - {reason}")

print("\nA person confirms it and runs again")
ok(ours.post(f"/api/runs/{run['id']}/decisions", json={"item_id": item["id"], "verdict": "same"}))
after = reconcile(ours, client_ids[0], PERIODS[-1])["summary"]
expect("claims went up by one", after["claim"]["count"], run["summary"]["claim"]["count"] + 1)

print("\nFirst supplier on the chase list")
print("  | " + ok(ours.get(f"/api/runs/{run['id']}/chase"))[0]["message"].replace("\n", "\n  | "))

print("\nThe other firm tries this firm's ids")
expect("read the run", theirs.get(f"/api/runs/{run['id']}").status_code, 404)
expect("read its items", theirs.get(f"/api/runs/{run['id']}/items").status_code, 404)
expect("download the working paper", theirs.get(f"/api/runs/{run['id']}/working-paper.xlsx").status_code, 404)
expect("start a run", theirs.post(f"/api/clients/{client_ids[0]}/runs", json={"period": "2026-11"}).status_code, 404)
expect("clients it can list", [c["id"] for c in ok(theirs.get("/api/clients"))], [client_ids[1]])

print("\nUploading one client's GSTR-2B to another")
with (folder / f"{CLIENTS[0][0]}-2026-11-gstr2b.json").open("rb") as f:
    r = theirs.post(
        f"/api/clients/{client_ids[1]}/uploads", data={"source": "portal", "period": "2026-11"}, files={"file": f}
    )
expect("refused", r.status_code, 422)
print(f"      {r.json()['detail']}")
print("\nAll steps behaved as expected.")
