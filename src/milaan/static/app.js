// Everything from the server goes onto the page as text, never as HTML: supplier names come from other
// companies' files.

const main = document.getElementById("main");
const notice = document.getElementById("notice");
let token = sessionStorage.getItem("milaan-token");

const NAMES = {
  claim: "Claim now", review: "To review", chase: "Chase suppliers", not_in_books: "Not in books",
  blocked: "Blocked", duplicate: "Booked twice", lapsed: "Lapsed",
};
const MEANING = {
  claim: "The books and GSTR-2B agree. Claim this credit in GSTR-3B.",
  review: "These look like the same document, but something differs. Decide, then run again.",
  chase: "You booked these, but the supplier has not reported them. No credit until they do.",
  not_in_books: "Suppliers reported these, but they are not in the purchase register.",
  blocked: "GSTR-2B says this credit is not available.",
  duplicate: "The same bill is in the books more than once.",
  lapsed: "The last date to claim these has passed.",
};

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  for (const [k, v] of Object.entries(props.attrs ?? {})) node.setAttribute(k, v);
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}
const rupees = (x) => Number(x).toLocaleString("en-IN", { style: "currency", currency: "INR" });
const documents = (n) => `${n} ${n === 1 ? "document" : "documents"}`;
const day = (iso) => iso.slice(0, 10).split("-").reverse().join("-");
const month = (p) => new Date(`${p}-01T00:00:00`).toLocaleDateString("en-IN", { month: "long", year: "numeric" });

function say(text, bad = false) {
  notice.textContent = text;
  notice.className = bad ? "bad" : "";
  clearTimeout(say.timer);
  say.timer = setTimeout(() => (notice.textContent = ""), bad ? 9000 : 4000);
}

async function api(path, { method = "GET", json, form, raw } = {}) {
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  if (json) headers["Content-Type"] = "application/json";
  const r = await fetch(`/api${path}`, { method, headers, body: json ? JSON.stringify(json) : form });
  if (r.status === 401 && token) signOut();
  if (!r.ok) {
    const { detail } = await r.json().catch(() => ({}));
    throw new Error(Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : detail ?? "The server did not respond.");
  }
  return raw ? r.blob() : r.status === 204 ? null : r.json();
}

// Runs an action from a button or form: shows what went wrong and prevents a second click meanwhile.
const act = (fn) => async (event) => {
  event.preventDefault();
  const button = event.submitter ?? event.currentTarget;
  button.disabled = true;
  try { await fn(event); } catch (e) { say(e.message, true); } finally { button.disabled = false; }
};

function signOut() {
  token = null;
  sessionStorage.removeItem("milaan-token");
  document.getElementById("firm").textContent = document.getElementById("person").textContent = "";
  document.getElementById("sign-out").hidden = true;
  signIn();
}
document.getElementById("sign-out").onclick = signOut;

function signIn() {
  const field = (label, name, type = "text", autocomplete = "off") =>
    el("label", {}, label, el("input", { name, type, required: true, autocomplete }));
  main.replaceChildren(el("form", {
    className: "sign-in",
    onsubmit: act(async (e) => {
      token = null;
      ({ token } = await api("/login", { method: "POST", json: Object.fromEntries(new FormData(e.target)) }));
      sessionStorage.setItem("milaan-token", token);
      await start();
    }),
  }, el("h1", {}, "Sign in"), field("Firm code", "firm", "text", "organization"), field("Email", "email", "email", "username"),
  field("Password", "password", "password", "current-password"), el("button", { className: "main" }, "Sign in")));
}

async function start() {
  const me = await api("/me");
  document.getElementById("firm").textContent = me.firm;
  document.getElementById("person").textContent = `${me.name}, ${me.role}`;
  document.getElementById("sign-out").hidden = false;
  await route();
}

async function route() {
  if (!token) return signIn();
  const [, page, id, bucket] = location.hash.split("/");
  try {
    if (page === "client") await clientPage(id);
    else if (page === "run") await runPage(id, bucket || "claim");
    else await clientsPage();
  } catch (e) { say(e.message, true); }
}
window.addEventListener("hashchange", route);

// Pages ----------------------------------------------------------------------------------------------

async function clientsPage() {
  const clients = await api("/clients");
  const row = (c) => el("tr", {},
    el("td", {}, el("a", { href: `#/client/${c.id}` }, c.name), el("small", {}, c.gstin)),
    el("td", {}, c.run_id ? el("a", { href: `#/run/${c.run_id}` }, month(c.period)) : "Not reconciled yet"),
    ...["claim", "review", "chase"].map((b) => el("td", { className: "number" },
      c.summary ? rupees(c.summary[b].itc) : "", c.summary ? el("small", {}, documents(c.summary[b].count)) : null)));
  main.replaceChildren(
    el("h1", {}, "Clients"),
    el("p", { className: "quiet" }, "You see the clients assigned to you. Partners see all of the firm's clients."),
    clients.length
      ? el("table", {}, el("thead", {}, el("tr", {}, el("th", {}, "Client"), el("th", {}, "Latest return"),
          ...["Claim now", "To review", "Chase suppliers"].map((t) => el("th", { className: "number" }, t)))),
        el("tbody", {}, ...clients.map(row)))
      : el("p", {}, "No clients are assigned to you. Ask a partner to assign one."));
}

async function clientPage(id) {
  const [clients, uploads] = await Promise.all([api("/clients"), api(`/clients/${id}/uploads`)]);
  const client = clients.find((c) => c.id === id);
  const now = new Date();
  const last = new Date(now.getFullYear(), now.getMonth() - 1, 15).toISOString().slice(0, 7);
  const period = el("input", { type: "month", value: sessionStorage.getItem("milaan-period") ?? last, required: true });

  const file = (source, title, hint, accept) => {
    const u = uploads.find((x) => x.source === source && x.period === period.value);
    return el("div", { className: "file" }, el("strong", {}, title),
      el("span", { className: "quiet" }, u ? `${u.filename}: ${documents(u.doc_count)}, uploaded by ${u.uploaded_by}` : hint),
      el("input", {
        type: "file", accept, attrs: { "aria-label": `Upload ${title}` },
        onchange: async (e) => {
          const form = new FormData();
          form.set("source", source); form.set("period", period.value); form.set("file", e.target.files[0]);
          try {
            const r = await api(`/clients/${id}/uploads`, { method: "POST", form });
            say(`Read ${documents(r.doc_count)} from ${r.filename}`);
            await clientPage(id);
          } catch (err) { say(err.message, true); e.target.value = ""; }
        },
      }),
      u?.warnings.length ? el("ul", { className: "warnings" }, ...u.warnings.slice(0, 8).map((w) => el("li", {}, w)),
        u.warnings.length > 8 ? el("li", {}, `and ${u.warnings.length - 8} more`) : null) : null);
  };
  const files = el("div", { className: "files" });
  const show = () => {
    sessionStorage.setItem("milaan-period", period.value);
    files.replaceChildren(
      file("books", "Purchase register", "Excel or CSV export from your accounting package", ".csv,.xlsx,.xlsm"),
      file("portal", "GSTR-2B", "JSON file downloaded from the GST portal", ".json"));
  };
  period.onchange = show;
  show();

  main.replaceChildren(
    el("h1", {}, client.name), el("p", { className: "quiet" }, client.gstin),
    el("div", { className: "row" }, el("label", {}, "Return period", period),
      el("button", {
        className: "main",
        onclick: act(async () => {
          const run = await api(`/clients/${id}/runs`, { method: "POST", json: { period: period.value } });
          location.hash = `#/run/${run.id}`;
        }),
      }, "Reconcile")),
    el("h2", {}, "Files for this month"), files,
    client.run_id ? el("p", {}, el("br"), el("a", { href: `#/run/${client.run_id}` }, `Open the latest result, ${month(client.period)}`)) : "");
}

async function runPage(id, bucket) {
  let run = await api(`/runs/${id}`);
  while (run.status === "queued" || run.status === "running") {
    main.replaceChildren(el("h1", {}, `Reconciling ${month(run.period)}`), el("p", { className: "quiet" }, "This page updates by itself."));
    await new Promise((r) => setTimeout(r, 700));
    if (!location.hash.includes(id)) return;
    run = await api(`/runs/${id}`);
  }
  if (run.status === "failed") return main.replaceChildren(el("h1", {}, "This run did not finish"), el("p", {}, run.error));

  const [clients, items] = await Promise.all([api("/clients"), api(`/runs/${id}/${bucket === "chase" ? "chase" : `items?bucket=${bucket}`}`)]);
  const client = clients.find((c) => c.id === run.client_id);
  const tab = (b, className = "") => el("button", {
    className, onclick: () => (location.hash = `#/run/${id}/${b}`), attrs: { "aria-pressed": b === bucket },
  }, NAMES[b], el("b", {}, rupees(run.summary[b].itc)), documents(run.summary[b].count));

  main.replaceChildren(
    el("div", { className: "row" },
      el("div", { style: "flex:1" }, el("h1", {}, `${client.name}, ${month(run.period)}`), el("a", { href: `#/client/${client.id}` }, "Files and earlier months")),
      el("button", {
        onclick: act(async () => {
          const url = URL.createObjectURL(await api(`/runs/${id}/working-paper.xlsx`, { raw: true }));
          el("a", { href: url, download: `${client.gstin}-${run.period}.xlsx` }).click();
          URL.revokeObjectURL(url);
        }),
      }, "Download working paper"),
      el("button", {
        onclick: act(async () => {
          const next = await api(`/clients/${client.id}/runs`, { method: "POST", json: { period: run.period } });
          location.hash = `#/run/${next.id}/${bucket}`;
        }),
      }, "Run again")),
    el("section", { className: "result" }, tab("claim", "claimable"),
      el("div", { className: "tabs" }, ...Object.keys(NAMES).slice(1).map((b) => tab(b)))),
    el("p", {}, MEANING[bucket]),
    ...(bucket === "chase" ? items.map(supplierCard) : [
      items.length ? el("div", { className: "sides" }, el("span", {}, "Books"), el("span"), el("span", {}, "GSTR-2B")) : "",
      ...items.map((i) => pair(id, i))]),
    !items.length ? el("p", { className: "quiet" }, "Nothing here for this month.") : "",
    bucket !== "chase" && run.summary[bucket].count > items.length
      ? el("p", { className: "quiet" }, el("br"), `Showing the largest ${items.length} of ${run.summary[bucket].count}. The working paper has them all.`) : "");
}

function pair(runId, item) {
  const side = (d, missing) => d
    ? el("div", { className: "side" }, el("span", { className: "tax" }, rupees(["igst", "cgst", "sgst", "cess"].reduce((t, h) => t + Number(d[h]), 0))),
        el("b", {}, d.number), el("div", {}, d.supplier),
        el("div", { className: "quiet" }, `${d.gstin}, ${day(d.date)}${d.doc_type === "CN" ? ", credit note" : ""}`))
    : el("div", { className: "side empty" }, missing);
  const decide = (verdict, label) => el("button", {
    onclick: act(async (e) => {
      const box = e.currentTarget.parentElement;
      await api(`/runs/${runId}/decisions`, { method: "POST", json: { item_id: item.id, verdict } });
      box.querySelectorAll("button").forEach((b) => b.remove());
      box.append(el("b", {}, verdict === "same" ? "Marked as the same. Run again to claim it." : "Marked as different. Run again to apply."));
    }),
  }, label);
  return el("article", { className: `pair ${item.bucket}` },
    side(item.books, "Not booked"), el("div", { className: "spine", attrs: { "aria-hidden": true } }), side(item.portal, "Not reported by the supplier"),
    item.reasons.length || item.bucket === "review" ? el("div", { className: "why" },
      el("ul", {}, ...item.reasons.map((r) => el("li", {}, r)), el("li", { className: "act" }, item.action)),
      ...(item.bucket === "review" && item.books && item.portal ? [decide("same", "Same document"), decide("different", "Different")] : [])) : null);
}

const supplierCard = (s) => el("article", { className: "supplier" },
  el("div", { className: "top" }, el("b", {}, s.supplier), el("span", { className: "quiet" }, s.gstin),
    el("span", {}, `${s.invoices} ${s.invoices === 1 ? "invoice" : "invoices"}, claim by ${day(s.claim_by)}`), el("b", {}, rupees(s.itc))),
  el("details", {}, el("summary", {}, "Message to the supplier"), el("pre", {}, s.message),
    el("button", { onclick: act(async () => { await navigator.clipboard.writeText(s.message); say("Message copied"); }) }, "Copy message")));

if (token) start().catch((e) => say(e.message, true)); else signIn();
