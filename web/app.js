const TENANT = "demo";
let currentRun = null;
let mailMode = "mock";

const $ = (id) => document.getElementById(id);

const KIND = {
  nudge: ["Friendly nudge", "✉️"],
  firm_reminder: ["Firm reminder", "⏰"],
  schedule_call: ["Book a call", "📞"],
  none: ["No action", "—"],
};

const PLAN_LABELS = {
  demo: 'Show me the plan <span aria-hidden="true">→</span>',
  google: 'Plan with my Sheet <span aria-hidden="true">→</span>',
};

const AUDIT_LABELS = {
  "invoice.recovered": "Invoice found",
  "discovery.completed": "Records checked",
  "reconciliation.completed": "Payments matched",
  "decision.made": "Decision explained",
  "plan.completed": "Plan prepared",
  "run.planned": "Plan ready",
  "approval.granted": "You approved",
  "action.executed": "Action sent",
  "action.failed": "Action failed",
  "verification.completed": "Delivery checked",
  "run.completed": "All done",
  "run.failed": "Run stopped",
  "run.cancelled": "Run stopped",
  "approval.violation": "Safety stop",
  "report.written": "Google Doc updated",
  "report.failed": "Google Doc issue",
};

const ACTOR_LABELS = {
  human: "You",
  orchestrator: "Settle",
  discover: "Settle",
  reconcile: "Settle",
  decide: "Settle",
  act: "Settle",
  verify: "Settle",
};

const HINTS = {
  1: "Next: press the big blue button.",
  2: "Next: check the cards, then press Approve.",
  3: "Done. Open “See the full proof” if you want the details.",
};

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      "X-Tenant-Id": TENANT,
      ...(options.headers || {}),
    },
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.message || `Request failed (${response.status})`);
  return body;
}

function showError(message) {
  const box = $("error");
  box.textContent = message;
  box.classList.remove("hidden");
  box.scrollIntoView({ behavior: "smooth", block: "center" });
}
function clearError() { $("error").classList.add("hidden"); }

function setActiveStep(step, scroll = false) {
  document.querySelectorAll(".progress-step").forEach((el) => {
    const n = Number(el.dataset.step);
    el.classList.toggle("is-active", n === step);
    el.classList.toggle("is-done", n < step);
  });
  document.querySelectorAll(".panel").forEach((el) =>
    el.classList.toggle("is-active", Number(el.id.replace("panel-", "")) === step)
  );
  $("next-hint").innerHTML = `<span class="arrow">→</span> ${esc(HINTS[step] || "")}`;
  if (scroll) {
    window.scrollTo({ top: 0, behavior: "smooth" });
  }
}

function googleId(value) {
  const text = (value || "").trim();
  if (!text) return undefined;
  const match = text.match(/\/d\/([A-Za-z0-9_-]+)|\/folders\/([A-Za-z0-9_-]+)|[?&]id=([A-Za-z0-9_-]+)/);
  return match ? (match[1] || match[2] || match[3]) : text;
}

function initials(name) {
  return String(name || "?")
    .split(/\s+/)
    .slice(0, 2)
    .map((part) => part[0] || "")
    .join("")
    .toUpperCase();
}

function money(amount, currency) {
  try {
    return Number(amount).toLocaleString(undefined, {
      style: "currency",
      currency: currency || "USD",
      maximumFractionDigits: 0,
    });
  } catch {
    return `${currency || ""} ${Number(amount).toLocaleString()}`;
  }
}

function friendlySummary(run) {
  if (!run) return "Plan a run to see what Settle suggests.";
  const count = run.plan.length;
  if (!count) return "No follow-ups needed — everyone is settled.";
  const clients = new Set(run.plan.map((a) => a.client_id)).size;
  const noun = count === 1 ? "follow-up" : "follow-ups";
  const clientNoun = clients === 1 ? "client" : "clients";
  return `${count} ${noun} for ${clients} ${clientNoun} ready. Nothing sent yet.`;
}

function statusText(status) {
  return {
    awaiting_approval: "Waiting for you",
    planning: "Planning…",
    completed: "Completed",
    cancelled: "Stopped",
    failed: "Failed",
  }[status] || status || "No run yet";
}

async function loadMailState() {
  try {
    const health = await api("/health");
    mailMode = health.mail || "mock";
    const chip = $("mail-state");
    chip.textContent = {
      gmail: "Gmail connected",
      "gmail-drafts": "Gmail drafts only",
      "gmail-read-only": "Gmail read only",
      "gmail-dry-run": "Gmail dry run",
      mock: "Mock inbox",
    }[mailMode] || mailMode;
    chip.classList.toggle("live", mailMode.startsWith("gmail"));
    $("mail-note").textContent = {
      gmail: "Live Gmail is connected. Only approved actions can send.",
      "gmail-drafts": "Drafts only. Nothing is sent until you press Send in Gmail.",
      "gmail-read-only": "Settle reads your inbox. No drafts are created.",
      "gmail-dry-run": "Dry run. Nothing real is sent.",
      mock: "Nothing real was sent. This demo uses a mock mailbox.",
    }[mailMode] || "Check the mailbox mode before approving.";
    $("result-label").textContent = mailMode === "gmail-drafts" ? "drafts saved" : "updates completed";
    $("help-mail-note").textContent = {
      gmail: "Live Gmail is connected. Only approved actions can send.",
      "gmail-drafts": "Drafts only. Settle never presses Send — you do.",
      "gmail-read-only": "Read only. Settle never changes your Gmail.",
      "gmail-dry-run": "Dry run. Nothing real is sent.",
      mock: "This demo uses a mock mailbox. No real emails are sent.",
    }[mailMode] || "Check the mailbox mode before approving.";
  } catch { /* keep the default chip */ }
}

function renderInvoiceDates(rows) {
  const wrap = $("invoice-table-wrap");
  const body = $("invoice-rows");
  if (!rows.length) {
    wrap.hidden = true;
    body.innerHTML = "";
    return;
  }
  wrap.hidden = false;
  body.innerHTML = rows.map((row) => `
    <tr>
      <td><b>${esc(row.Invoice || "")}</b></td>
      <td>${esc((row.Client || "").slice(0, 60))}</td>
      <td>${esc(row["Invoice date"] || "—")}</td>
      <td>${esc(row.Status || "")}
        <button class="btn-text row-paid" data-invoice="${esc(row.Invoice || "")}" type="button">Mark paid</button>
      </td>
    </tr>`).join("");
}

async function loadInvoiceDates() {
  try {
    const data = await api("/sheets/invoices");
    renderInvoiceDates(data.rows || []);
  } catch { /* leave table hidden */ }
}

async function loadGmailControls() {
  const real = mailMode.startsWith("gmail");
  $("gmail-controls").classList.toggle("hidden", !real);
  $("gmail-panel-note").classList.toggle("hidden", real);
  if (!real) return;
  try {
    const data = await api("/gmail/mode");
    $("gmail-mode-select").value = data.mode || "drafts";
  } catch { /* keep default */ }
  await loadInvoiceDates();
}

async function importInvoices() {
  const btn = $("import-gmail-btn");
  btn.disabled = true;
  btn.textContent = "Reading your Gmail…";
  try {
    const data = await api("/gmail/invoices");
    $("import-status").textContent =
      `Read ${data.scanned} messages, found ${data.found} invoice${data.found === 1 ? "" : "s"}. ${data.detail}`;
    await loadInvoiceDates();
  } catch (error) {
    $("import-status").textContent = `Could not read Gmail: ${error.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Read my Gmail & add invoice dates";
  }
}

async function setGmailMode() {
  try {
    const data = await api("/gmail/mode", {
      method: "POST",
      body: JSON.stringify({ mode: $("gmail-mode-select").value }),
    });
    $("import-status").textContent =
      data.mode === "read-only"
        ? "Settle will now only read Gmail. No drafts will be created."
        : "Settle will create drafts after approval. You still press Send in Gmail.";
  } catch (error) {
    $("import-status").textContent = `Could not change mode: ${error.message}`;
  }
  await loadMailState();
  await loadGmailControls();
}

async function loadMetrics() {
  try {
    const m = await api("/metrics");
    const items = [
      ["Runs planned", m.runs_created],
      ["Approved & sent", m.actions_sent],
      ["Duplicates prevented", m.duplicates_suppressed],
    ];
    $("metrics").innerHTML = items.map(([label, value]) =>
      `<div class="metric"><div class="value">${esc(value)}</div><div class="label">${esc(label)}</div></div>`
    ).join("");
  } catch (err) { showError(err.message); }
}

function updateApprovalState() {
  const checks = [...document.querySelectorAll(".action-check")];
  const selected = checks.filter((el) => el.checked).length;
  const canApprove = !!currentRun && ["awaiting_approval", "planning"].includes(currentRun.status);

  $("selection-count").textContent = `${selected} of ${checks.length} ticked`;
  $("approve-btn").disabled = !canApprove || selected === 0;
  const approveNoun = mailMode === "gmail-drafts" ? "draft" : "update";
  $("approve-btn").innerHTML = canApprove
    ? `Approve ${selected} ${approveNoun}${selected === 1 ? "" : "s"} <span aria-hidden="true">→</span>`
    : 'Approve &amp; execute <span aria-hidden="true">→</span>';
  $("cancel-btn").disabled = !canApprove;

  if (canApprove) {
    const noun = mailMode === "gmail-drafts" ? "draft" : "update";
    $("approval-title").textContent = `Ready to ${mailMode === "gmail-drafts" ? "prepare" : "send"} ${selected} ${noun}${selected === 1 ? "" : "s"}`;
    $("approval-hint").textContent = mailMode === "gmail-drafts"
      ? "Untick anyone you don’t want a draft for. Nothing sends automatically."
      : "Untick anyone you don’t want contacted.";
  } else {
    $("approval-title").textContent = "Nothing sends now";
    $("approval-hint").textContent = currentRun
      ? `This demo run is ${statusText(currentRun.status).toLowerCase()}.`
      : "Show me the plan to unlock approval.";
  }

  document.querySelectorAll(".action-card").forEach((card) => {
    const input = card.querySelector(".action-check");
    card.classList.toggle("is-approved", !!input?.checked);
  });
}

function renderDocReport(run) {
  const box = $("doc-report");
  const status = run.doc_report_status;
  if (!status) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  box.classList.remove("hidden");
  const isDemo = mailMode === "mock" || mailMode === "gmail-dry-run";
  if (status === "written") {
    box.textContent = isDemo
      ? "Demo payment report prepared: paid, pending, half paid and next steps. Connect a Google Doc to write it for real."
      : "Google Doc updated with a plain-English payment report: paid, pending, half paid and next steps.";
  } else if (status === "already-written") {
    box.textContent = "The Google Doc already has this run’s report. No duplicate entry was added.";
  } else {
    box.textContent = "The Google Doc could not be updated. Your drafts and audit proof are still safe.";
  }
}

function renderRun(run) {
  currentRun = run;
  $("summary").textContent = friendlySummary(run);
  $("summary-done").textContent = run.results.length
    ? mailMode === "gmail-drafts"
      ? `${run.results.length} drafts saved in Gmail. Nothing was sent.`
      : `${run.results.length} updates completed in the demo mailbox.`
    : "Your results will appear here.";
  renderDocReport(run);
  const chip = $("run-status");
  chip.textContent = statusText(run.status);
  chip.className = `status-chip ${esc(run.status)}`;

  const plan = $("plan");
  const canApprove = ["awaiting_approval", "planning"].includes(run.status);

  if (!run.plan.length) {
    plan.innerHTML = '<p class="empty">No follow-ups proposed — everyone is settled.</p>';
  } else {
    plan.innerHTML = run.plan.map((a) => {
      const [label, icon] = KIND[a.kind] || [a.kind, "•"];
      const channel = a.channel === "calendar"
        ? "Books a 15-minute call"
        : "Sends an email";
      const deferred = a.send_after ? " · outside business hours, so it’s scheduled" : "";
      return `
        <label class="action-card">
          <input type="checkbox" class="action-check" value="${esc(a.id)}" ${canApprove ? "checked" : ""} ${canApprove ? "" : "disabled"} />
          <div>
            <div class="action-top">
              <div class="avatar">${esc(initials(a.client_name))}</div>
              <div class="action-identity">
                <h3>${esc(a.client_name)}</h3>
                <p>${esc(a.invoice_number)} · ${esc(money(a.amount, a.currency))} · ${esc(a.risk)} risk</p>
              </div>
              <span class="kind-pill ${esc(a.kind)}">${esc(icon)} ${esc(label)}</span>
            </div>
            <div class="why">
              <span class="why-label">Why Settle chose this</span>
              <ul>${a.rationale.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>
            </div>
            <div class="channel-note">${esc(channel)}${esc(deferred)}</div>
          </div>
        </label>`;
    }).join("");
  }

  document.querySelectorAll(".action-check").forEach((input) =>
    input.addEventListener("change", updateApprovalState)
  );
  updateApprovalState();
  renderResults(run);
  setActiveStep(canApprove ? 2 : 3, true);
}

function renderResults(run) {
  const results = $("results");
  $("result-count").textContent = String(run.results.length);
  if (!run.results.length) {
    results.innerHTML = '<p class="empty">Execution results will appear here.</p>';
    return;
  }
  const names = Object.fromEntries(run.plan.map((a) => [a.id, a.client_name]));
  results.innerHTML = run.results.map((r) => {
    const ok = r.status !== "failed";
    return `
      <div class="result ${ok ? "" : "failed"}">
        <span class="result-mark">${ok ? "✓" : "!"}</span>
        <div>
          <strong>${esc(names[r.action_id] || r.client_id)} · ${esc(r.status)}</strong>
          <small>${esc(r.detail)}${r.external_ref ? ` · ${esc(r.external_ref)}` : ""}</small>
        </div>
      </div>`;
  }).join("");
}

function plural(n, singular, pluralForm = `${singular}s`) {
  return `${n || 0} ${n === 1 ? singular : pluralForm}`;
}

function actionFor(id) {
  return currentRun?.plan?.find((a) => a.id === id);
}

function clientNameFor(id) {
  return actionFor(id)?.client_id
    ? actionFor(id).client_name
    : currentRun?.plan?.find((a) => a.client_id === id)?.client_name || "a client";
}

function actorLabel(actor) {
  return ACTOR_LABELS[actor] || "Settle";
}

function simplifyRationale(text) {
  let value = String(text || "").replace(/^Gemini:\s*/i, "");
  value = value.replace(
    /Invoice was missing from the sheet; recovered from Drive before deciding\./i,
    "The invoice was missing from your records, so Settle found it in Drive first."
  );
  value = value.replace(
    /(\d+) reminders were ignored - escalating to a call instead of sending another email\./i,
    (_, n) => `${n} reminders were ignored, so Settle booked a call instead of sending another email.`
  );
  value = value.replace(
    /(\d+) days overdue - a firm reminder with a clear deadline is warranted\./i,
    (_, n) => `It is ${n} days overdue, so a firm reminder with a clear deadline makes sense.`
  );
  value = value.replace(/(\d+) day\(s\)/g, (_, n) => `${n} ${Number(n) === 1 ? "day" : "days"}`);
  value = value.replace(
    /Only (\d+) (day|days) late and payment history is good - a light, friendly nudge protects the relationship\./i,
    (_, n) => `It is ${n} ${Number(n) === 1 ? "day" : "days"} late and their payment history is good, so a friendly nudge protects the relationship.`
  );
  value = value.replace(/Payment history is weak \(score [\d.]+\)/gi, "their payment history has been unreliable");
  return value.replace(/\s+-\s+/g, ". ");
}

function simplifyError(text) {
  const value = String(text || "the run hit a problem").replace(/[A-Za-z]+Error:\s*/g, "");
  return /timed out/i.test(value)
    ? "it took too long and was stopped safely"
    : value.slice(0, 160);
}

function kindLabel(kind, fallback = "follow-up") {
  return KIND[kind]?.[0] || fallback;
}

function decisionPhrase(kind) {
  if (kind === "schedule_call") return "chose to book a call";
  if (kind === "none") return "chose to take no action";
  return `chose a ${kindLabel(kind).toLowerCase()}`;
}

function actionVerb(kind, channel) {
  if (kind === "schedule_call" || channel === "calendar") return "booked a call for";
  return `sent the ${kindLabel(kind).toLowerCase()} to`;
}

function friendlyAudit(e) {
  const p = e.payload || {};
  switch (e.event_type) {
    case "invoice.recovered":
      return `Settle found a missing invoice for ${clientNameFor(p.client_id)} in Drive before making a decision.`;

    case "discovery.completed": {
      const errors = p.errors?.length
        ? " A few records could not be read, but Settle continued safely."
        : "";
      return `Settle checked ${plural(p.clients, "client")}, ${plural(p.invoices, "invoice")} and ${plural(p.payment_signals, "payment update")}.${errors}`;
    }

    case "reconciliation.completed": {
      const paid = plural(p.paid, "invoice");
      const outstanding = plural(p.outstanding, "invoice");
      const recovered = p.recovered ? " One missing invoice was found in Drive." : "";
      return `${paid} ${p.paid === 1 ? "was" : "were"} already paid. ${outstanding} still ${p.outstanding === 1 ? "needs" : "need"} attention.${recovered}`;
    }

    case "decision.made": {
      const action = actionFor(p.action_id);
      const who = action?.client_name || clientNameFor(p.client_id);
      const reasons = (p.rationale || []).map(simplifyRationale).filter(Boolean);
      return `For ${who}, Settle ${decisionPhrase(p.kind)}.${reasons.length ? ` Why: ${reasons.join(" ")}` : ""}`;
    }

    case "plan.completed":
      return `Settle prepared ${plural(p.actions, "follow-up")}. Nothing was sent before your approval.`;

    case "run.planned":
      return `Your plan is ready with ${plural(p.actions, "follow-up")}. Nothing has been sent yet.`;

    case "approval.granted": {
      const count = p.action_ids?.length || 0;
      const note = p.note ? ` You noted: “${p.note}”.` : "";
      return `You approved ${plural(count, "follow-up")}.${note}`;
    }

    case "action.executed": {
      const action = actionFor(p.action_id);
      const who = action?.client_name || clientNameFor(p.client_id);
      const kind = p.kind || action?.kind;
      const verb = actionVerb(kind, action?.channel);
      const place = action?.channel === "calendar" ? "demo calendar" : "demo mailbox";
      if (p.duplicate_suppressed) return `Duplicate prevented for ${who}. Nothing was created twice.`;
      if (p.status === "sent") {
        if (mailMode === "gmail-drafts") {
          return `Settle saved a draft for ${who} in Gmail. Nothing was sent; the draft is waiting for you.`;
        }
        return `Settle ${verb} ${who} in the ${place}.`;
      }
      return `Settle could not complete the ${kindLabel(kind).toLowerCase()} for ${who}.`;
    }

    case "action.failed":
      return "One update could not be completed. Settle recorded the problem and kept the rest of the run safe.";

    case "verification.completed": {
      const violations = p.violations?.length || 0;
      const verifiedNoun = mailMode === "gmail-drafts" ? "draft" : "update";
      const base = `Settle checked ${plural(p.approvals_checked, "approved action")}: ${plural(p.verified, verifiedNoun)} verified and ${plural(p.failed, "problem")}.`;
      return violations
        ? `${base} A safety check stopped ${plural(violations, "unapproved action")}.`
        : `${base} Every completed update was verified.`;
    }

    case "approval.violation":
      return `Safety check stopped ${plural(p.action_ids?.length || 0, "unapproved action")}. Nothing outside your approval was allowed.`;

    case "report.written":
      if (p.detail?.includes("already appended")) {
        return "The Google Doc already had this run’s report, so no duplicate was added.";
      }
      if (mailMode === "mock" || mailMode === "gmail-dry-run") {
        return `Settle prepared a demo payment report with ${plural(p.rows, "status row")}. Connect a Google Doc to write it for real.`;
      }
      return `Settle added a plain-English payment report to the Google Doc with ${plural(p.rows, "status row")}.`;

    case "report.failed":
      return "Settle could not update the Google Doc. Your Gmail drafts and audit proof are still safe.";

    case "run.completed":
      return `All done. ${plural(p.sent, mailMode === "gmail-drafts" ? "draft" : "update")} ${mailMode === "gmail-drafts" ? "prepared" : "completed"} and ${plural(p.failed, "problem")}.`;

    case "run.failed":
      return `The run stopped safely because ${simplifyError(p.error)}.`;

    case "run.cancelled":
      return "You stopped this run before anything was sent.";

    default:
      return "Settle recorded this step. Technical details are available below if you need them.";
  }
}

async function loadAudit(runId) {
  const data = await api(`/runs/${encodeURIComponent(runId)}/audit`);
  const chain = $("chain");
  chain.textContent = data.chain_valid
    ? `proof verified · ${data.count} steps`
    : "proof broken";
  chain.className = `chip ${data.chain_valid ? "good" : "bad"}`;

  const label = (e) => {
    if (e.event_type === "report.written") {
      const detail = e.payload?.detail || "";
      if (detail.includes("Demo payment report")) return "Report prepared";
      if (detail.includes("Dry run")) return "Report dry run";
    }
    return AUDIT_LABELS[e.event_type] || e.event_type.replaceAll("_", " ");
  };
  $("audit").innerHTML = data.events.map((e) => `
    <details class="audit-event">
      <summary><b>${esc(label(e))}</b> · ${esc(actorLabel(e.actor))}</summary>
      <div class="audit-body">
        <div class="audit-plain">${esc(friendlyAudit(e))}</div>
        <details class="audit-tech">
          <summary>Technical details</summary>
          <pre>${esc(JSON.stringify(e.payload, null, 2))}
${esc(e.timestamp)} · ${esc(String(e.hash).slice(0, 12))}…</pre>
        </details>
      </div>
    </details>`).join("");
}

async function plan(mode = "demo") {
  clearError();
  const button = mode === "google" ? $("plan-google-btn") : $("plan-btn");
  button.disabled = true;
  button.textContent = "Preparing…";
  try {
    const body = {
      goal: mode === "google" ? $("goal-google").value : $("goal").value,
      fresh: $("fresh").checked,
      spreadsheet_id: mode === "google" ? googleId($("sheet-id").value) : undefined,
      audit_doc_id: mode === "google" ? googleId($("doc-id").value) : undefined,
      drive_folder_id: mode === "google" ? googleId($("folder-id").value) : undefined,
    };
    const run = await api("/runs", { method: "POST", body: JSON.stringify(body) });
    renderRun(run);
    await loadAudit(run.id);
    await loadMetrics();
  } catch (err) { showError(err.message); }
  finally {
    button.disabled = false;
    button.innerHTML = PLAN_LABELS[mode];
  }
}

async function approve() {
  if (!currentRun) return;
  clearError();
  const ids = [...document.querySelectorAll(".action-check:checked")].map((el) => el.value);
  if (!ids.length) { showError("Tick at least one client to approve."); return; }
  const button = $("approve-btn");
  button.disabled = true;
  button.textContent = mailMode === "gmail-drafts" ? "Saving drafts…" : "Sending…";
  try {
    const run = await api(`/runs/${currentRun.id}/approve`, {
      method: "POST",
      body: JSON.stringify({ action_ids: ids, approver: "demo-user" }),
    });
    renderRun(run);
    await loadAudit(run.id);
    await loadMetrics();
  } catch (err) { showError(err.message); }
  finally { updateApprovalState(); }
}

async function cancel() {
  if (!currentRun) return;
  try {
    const run = await api(`/runs/${currentRun.id}/cancel`, { method: "POST" });
    renderRun(run);
    await loadAudit(run.id);
  } catch (err) { showError(err.message); }
}

async function runEvaluation() {
  clearError();
  const button = $("eval-btn");
  button.disabled = true;
  button.textContent = "Running…";
  try {
    const report = await api("/evaluation/run", { method: "POST" });
    const rows = report.scenarios.map((s) => `
      <div class="eval-row"><span>${esc(s.name)}<br><small>expected ${esc(s.expected)} · got ${esc(s.actual)}</small></span>
      <span class="${s.passed ? "ok" : "bad"}">${s.passed ? "PASS" : "FAIL"}</span></div>`).join("");
    const safety = Object.entries(report.safety_checks).map(([k, v]) => `
      <div class="eval-row"><span>${esc(k.replaceAll("_", " "))}</span><span class="${v ? "ok" : "bad"}">${v ? "PASS" : "FAIL"}</span></div>`).join("");
    $("evaluation").innerHTML = `
      <div class="eval-row"><b>Decision accuracy</b><b>${(report.accuracy * 100).toFixed(0)}% (${report.passed}/${report.total})</b></div>
      <div class="eval-row"><b>Safety checks</b><b>${Object.values(report.safety_checks).filter(Boolean).length}/${Object.keys(report.safety_checks).length}</b></div>
      <div class="eval-row"><b>200-client plan</b><b>${esc(report.scale.elapsed_ms)} ms</b></div>
      <h3 style="margin-top:12px">Decisions</h3>${rows}
      <h3 style="margin-top:12px">Safety</h3>${safety}`;
  } catch (err) { showError(err.message); }
  finally { button.disabled = false; button.textContent = "Run safety check"; }
}

async function resetDemo() {
  try {
    await api("/demo/reset", { method: "POST" });
    currentRun = null;
    $("plan").innerHTML = '<p class="empty">Proposed actions will appear here.</p>';
    $("results").innerHTML = '<p class="empty">Execution results will appear here.</p>';
    $("result-count").textContent = "0";
    $("audit").innerHTML = '<p class="empty">Proof steps will appear here.</p>';
    $("evaluation").innerHTML = '<p class="empty">No check yet. Press “Run safety check” to see the report.</p>';
    $("summary").textContent = "Plan a run to see what Settle suggests.";
    $("summary-done").textContent = "Your results will appear here.";
    $("doc-report").classList.add("hidden");
    $("doc-report").textContent = "";
    $("run-status").textContent = "No run yet";
    $("run-status").className = "status-chip";
    $("chain").textContent = "no proof yet";
    $("chain").className = "chip";
    updateApprovalState();
    setActiveStep(1, true);
    await loadMetrics();
  } catch (err) { showError(err.message); }
}

function openHelp() { $("help-modal").hidden = false; }
function closeHelp() {
  $("help-modal").hidden = true;
  try { localStorage.setItem("settle-help-seen", "1"); } catch { /* ignore */ }
}

function assistantContext() {
  const checks = [...document.querySelectorAll(".action-check")];
  return {
    step: Number(document.querySelector(".progress-step.is-active")?.dataset.step || 1),
    status: currentRun?.status || null,
    summary: $("summary").textContent,
    selected: checks.filter((el) => el.checked).length,
    total: checks.length,
    mail_mode: mailMode,
  };
}

function assistantHtml(text) {
  return esc(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
}

function appendAssistantMessage(role, text, className = "") {
  const node = document.createElement("div");
  node.className = `assistant-message ${role} ${className}`.trim();
  node.innerHTML = assistantHtml(text);
  $("assistant-messages").appendChild(node);
  $("assistant-messages").scrollTop = $("assistant-messages").scrollHeight;
  return node;
}

function renderSuggestions(items) {
  $("assistant-suggestions").innerHTML = items
    .map((item) => `<button type="button" class="assistant-suggestion">${esc(item)}</button>`)
    .join("");
}

function openAssistant() {
  $("assistant-panel").hidden = false;
  if (!$("assistant-messages").children.length) {
    appendAssistantMessage(
      "guide",
      "Hi! I’m the Settle guide. Ask me what to do next, why a client got a certain action, or what the proof means."
    );
    renderSuggestions([
      "How do I start?",
      "Will it really send emails?",
      "What does the proof mean?",
    ]);
  }
  $("assistant-input").focus();
}

function closeAssistant() { $("assistant-panel").hidden = true; }

async function askAssistant(question) {
  const text = (question || "").trim();
  if (!text) return;
  appendAssistantMessage("user", text);
  $("assistant-input").value = "";
  const thinking = appendAssistantMessage("guide", "Thinking…", "thinking");
  try {
    const body = { question: text, ...assistantContext() };
    const result = await api("/assistant/ask", {
      method: "POST",
      body: JSON.stringify(body),
    });
    thinking.remove();
    appendAssistantMessage("guide", result.answer);
    renderSuggestions(result.suggestions || []);
  } catch (err) {
    thinking.remove();
    appendAssistantMessage("guide", `Sorry, I couldn’t answer that. ${err.message}`);
  }
}

$("plan-btn").addEventListener("click", () => plan("demo"));
$("plan-google-btn").addEventListener("click", () => plan("google"));
$("approve-btn").addEventListener("click", approve);
$("cancel-btn").addEventListener("click", cancel);
$("eval-btn").addEventListener("click", runEvaluation);
$("reset-btn").addEventListener("click", resetDemo);
$("again-btn").addEventListener("click", resetDemo);
$("help-btn").addEventListener("click", openHelp);
$("close-help").addEventListener("click", closeHelp);
$("help-got-it").addEventListener("click", closeHelp);
$("help-modal").addEventListener("click", (event) => {
  if (event.target === $("help-modal")) closeHelp();
});
$("assistant-fab").addEventListener("click", openAssistant);
$("assistant-close").addEventListener("click", closeAssistant);
$("assistant-form").addEventListener("submit", (event) => {
  event.preventDefault();
  askAssistant($("assistant-input").value);
});
$("assistant-suggestions").addEventListener("click", (event) => {
  const button = event.target.closest(".assistant-suggestion");
  if (button) askAssistant(button.textContent);
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    if (!$("assistant-panel").hidden) closeAssistant();
    else if (!$("help-modal").hidden) closeHelp();
  }
});
$("select-all").addEventListener("click", () => {
  document.querySelectorAll(".action-check").forEach((el) => { el.checked = true; });
  updateApprovalState();
});
$("clear-all").addEventListener("click", () => {
  document.querySelectorAll(".action-check").forEach((el) => { el.checked = false; });
  updateApprovalState();
});
document.querySelectorAll(".chip[data-goal]").forEach((el) =>
  el.addEventListener("click", () => {
    $("goal").value = el.dataset.goal;
    $("goal").focus();
  })
);

$("import-gmail-btn").addEventListener("click", importInvoices);
$("refresh-sheet-btn").addEventListener("click", loadInvoiceDates);
$("gmail-mode-select").addEventListener("change", setGmailMode);
$("invoice-rows").addEventListener("click", async (event) => {
  const btn = event.target.closest(".row-paid");
  if (!btn) return;
  btn.disabled = true;
  try {
    const data = await api("/sheets/edit", {
      method: "POST",
      body: JSON.stringify({ invoice: btn.dataset.invoice, column: "Status", value: "Paid" }),
    });
    $("import-status").textContent = data.detail;
    await loadInvoiceDates();
  } catch (error) {
    $("import-status").textContent = `Could not update: ${error.message}`;
    btn.disabled = false;
  }
});

setActiveStep(1);
updateApprovalState();
loadMetrics();
loadMailState().then(loadGmailControls);

try {
  if (!localStorage.getItem("settle-help-seen")) openHelp();
} catch { /* ignore storage errors */ }
