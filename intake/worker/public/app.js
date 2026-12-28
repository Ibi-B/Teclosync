import {
  PUBLIC_CATALOGUE_INDEX_URL,
  renderPublishedPlaylists
} from "/catalogue.js";
import { buildSubmissionPreview, splitSubmissionIntoChunks } from "/preview.js";

const $ = (id) => document.getElementById(id);
const tokenInput = $("token");
const playlistInput = $("playlist-input");
const submitButton = $("submit");
const HISTORY_KEY = "teclosync.intake.history.v1";
let connected = false;
let pendingSubmissionKey = null;
let currentPreview = null;
let intakeLimits = null;

async function sha256Hex(bytes) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(digest)].map((value) => value.toString(16).padStart(2, "0")).join("");
}

function renderPreviewEntries(entries) {
  const container = $("preview-items");
  if (!container) return;
  container.replaceChildren();
  if (!entries.length) return;

  const fragment = document.createDocumentFragment();
  for (const entry of entries) {
    const row = document.createElement("div");
    row.className = "preview-item preview-item-" + entry.status;
    const index = document.createElement("span");
    index.className = "preview-index";
    index.textContent = "#" + entry.index;
    const label = document.createElement("span");
    label.className = "preview-item-label";
    label.textContent = "Playlist " + entry.index;
    const status = document.createElement("span");
    status.className = "preview-item-status";
    status.textContent = entry.status === "ready"
      ? "Ready for health check"
      : entry.status === "duplicate"
        ? "Duplicate in this batch"
        : "Invalid · " + (entry.reasonCode || "invalid");
    row.append(index, label, status);
    fragment.append(row);
  }
  container.append(fragment);
}

function renderPreview() {
  currentPreview = buildSubmissionPreview(playlistInput.value, intakeLimits || {});
  const p = currentPreview;
  $("stat-lines").textContent = p.lines.toLocaleString();
  $("stat-urls").textContent = p.unique.toLocaleString();
  $("stat-duplicates").textContent = p.duplicates.toLocaleString();
  $("stat-bad").textContent = p.badLines.toLocaleString();
  $("byte-count").textContent = p.bytes.toLocaleString() + " bytes";
  $("preview").classList.toggle("invalid", Boolean(playlistInput.value) && !p.valid);
  $("preview-state").textContent = !playlistInput.value.trim()
    ? "WAITING FOR INPUT"
    : p.playlistBody ? "M3U BODY DETECTED" : p.valid ? "READY TO SUBMIT" : "CHECK INPUT";

  const limits = p.limits;
  const maxMiB = (limits.maxSubmissionBytes / (1024 * 1024)).toFixed(0);
  let message = "Large submissions are split into bounded chunks and uploaded sequentially. Original 1-based indexes are preserved across chunks; source URLs are never displayed.";
  if (p.playlistBody) message = "This looks like an M3U channel playlist body. Submit playlist source URLs instead, one per line.";
  else if (p.bytes > limits.maxSubmissionBytes) message = "This submission is " +
    p.bytes.toLocaleString() + " bytes; the current per-submission safety budget is " + maxMiB +
    " MiB. Nothing has been truncated. Split the input into separate submissions.";
  else if (p.oversizedLine) message = "At least one input line is larger than a safe upload chunk or contains too many URLs. Split that line across multiple lines.";
  else if (p.tooManyChunks) message = "This input needs more than " + limits.maxChunks +
    " upload chunks. Nothing has been truncated. Submit it as multiple smaller groups.";
  else if (playlistInput.value.trim() && p.lines === 0) message = "No playlist source lines found.";
  else if (playlistInput.value.trim()) {
    message = p.unique.toLocaleString() + " unique source URL(s) ready across " +
      p.chunkCount.toLocaleString() + " sequential upload chunk(s). Estimated intake objects: " +
      p.estimatedIntakeObjects.toLocaleString() +
      " (one payload and one commit marker per chunk). Per-chunk guardrails: " +
      (limits.maxChunkBytes / (1024 * 1024)).toFixed(2) + " MiB, " +
      limits.maxChunkLines.toLocaleString() + " meaningful lines and " +
      limits.maxChunkItems.toLocaleString() + " indexed entries. R2 processing/reporting adds further operations.";
  }
  $("preview-message").textContent = message;
  renderPreviewEntries(p.entries);
  if (p.entriesTruncated) {
    const note = document.createElement("p");
    note.className = "hint";
    note.textContent = "Showing the first " + p.entries.length.toLocaleString() +
      " preview rows; all " + p.indexedItems.toLocaleString() +
      " source indexes are still counted and preserved.";
    $("preview-items").append(note);
  }
  submitButton.disabled = !(connected && p.valid && p.unique > 0);
}

function setConnection(value, message) {
  connected = value;
  $("connection").textContent = message;
  $("connection").classList.toggle("connected", value);
  $("connect").textContent = value ? "Connected" : "Connect";
  renderPreview();
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { ...(options.headers || {}), authorization: "Bearer " + tokenInput.value.trim() },
    cache: "no-store"
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || ("request_failed_" + response.status));
  return body;
}

function metric(label, value) {
  const node = document.createElement("div");
  node.className = "metric";
  const strong = document.createElement("strong");
  strong.textContent = Number(value || 0).toLocaleString();
  const span = document.createElement("span");
  span.textContent = label;
  node.append(strong, span);
  return node;
}
function setOverviewMetric(id, value) {
  $(id).textContent = Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString() : "—";
}
function switchView(view) {
  document.querySelectorAll(".nav-button").forEach((button) => {
    const active = button.dataset.view === view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  document.querySelectorAll("[data-view-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.viewPanel !== view;
  });
}
document.querySelectorAll(".nav-button").forEach((button) => {
  button.addEventListener("click", () => switchView(button.dataset.view));
});

async function refreshCatalogue() {
  $("overview-catalogue-state").textContent = "Refreshing public index…";
  try {
    // Public index is fetched by the browser. The Worker never reads it or the private manifest.
    const response = await fetch(PUBLIC_CATALOGUE_INDEX_URL, { cache: "no-store", mode: "cors" });
    if (!response.ok) throw new Error("public_index_unavailable");
    const catalogue = await response.json();
    const model = renderPublishedPlaylists($("published-playlists"), catalogue, document);
    if (!model) throw new Error("invalid_public_index");
    setOverviewMetric("overview-playlists", model.playlistCount);
    $("overview-catalogue-state").textContent = "Public release " + model.releaseId;
    $("catalogue-meta").textContent = "Release " + model.releaseId + " · " +
      model.channelCount.toLocaleString() + " published channels · generated " +
      model.generatedAt + " · links are taken from the public index.";
  } catch {
    $("overview-catalogue-state").textContent = "Public index unavailable";
    $("catalogue-meta").textContent = "The public catalogue index could not be loaded. No private source or health data is used as a fallback.";
    renderPublishedPlaylists($("published-playlists"), null, document);
    setOverviewMetric("overview-playlists", NaN);
  }
}

$("published-playlists").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-copy-url]");
  if (!button) return;
  const publishedUrl = button.dataset.copyUrl;
  if (!publishedUrl) return;
  try {
    await navigator.clipboard.writeText(publishedUrl);
    button.textContent = "Copied";
    button.classList.add("copied");
    window.setTimeout(() => {
      button.textContent = "Copy";
      button.classList.remove("copied");
    }, 1400);
  } catch {
    button.textContent = "Copy unavailable";
    window.setTimeout(() => { button.textContent = "Copy"; }, 1800);
  }
});

function renderReport(data) {
  const report = $("report");
  report.replaceChildren();
  if (!data.available) {
    const empty = document.createElement("div");
    empty.className = "report-empty";
    empty.textContent = "No applied health report is available yet.";
    report.append(empty);
    $("report-state").textContent = data.message || "No report available.";
    setOverviewMetric("overview-active", NaN);
    setOverviewMetric("overview-healthy", NaN);
    setOverviewMetric("overview-failed", NaN);
    return;
  }
  const summary = data.summary || {};
  const fields = [
    ["Added", "added"], ["Healthy", "ok"], ["Failed", "failed"], ["Checked", "checked"],
    ["Deferred", "deferred"], ["Skipped duplicates", "skippedDuplicates"],
    ["Invalid batches", "invalidBatches"], ["Active sources", "active"],
    ["Recent results reused", "reused"], ["Inconclusive checks", "inconclusive"],
    ["Rate-limited checks", "rateLimited"]
  ];
  for (const [label, key] of fields) report.append(metric(label, summary[key]));
  $("report-state").textContent = "Latest applied run · " + data.runId;
  $("report-meta").textContent = "Counts-only report · " +
    (data.updatedAt ? new Date(data.updatedAt).toLocaleString() : "timestamp unavailable");
  setOverviewMetric("overview-active", summary.active);
  setOverviewMetric("overview-healthy", summary.ok);
  setOverviewMetric("overview-failed", summary.failed);
}
async function refreshReport() {
  if (!connected) {
    $("report-state").textContent = "Connect in Add Playlists to load the latest applied health report.";
    return;
  }
  $("report-state").textContent = "Loading latest report…";
  try {
    renderReport(await api("/api/health/latest"));
  } catch (error) {
    $("report-state").textContent = error.message === "unauthorized" ? "Token rejected. Check the intake token." : "Could not load the latest report.";
    const empty = document.createElement("div");
    empty.className = "report-empty";
    empty.textContent = "Health report unavailable.";
    $("report").replaceChildren(empty);
  }
}

function readImportHistory() {
  try {
    const saved = JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
    if (!Array.isArray(saved)) return [];
    return saved.filter((item) =>
      item && typeof item.batchId === "string" && /^h0-[a-f0-9]{32}$/.test(item.batchId) &&
      typeof item.submittedAt === "string" && Number.isSafeInteger(item.lineCount) &&
      item.lineCount >= 0 && typeof item.sha256Prefix === "string" && /^[a-f0-9]{16}$/.test(item.sha256Prefix) &&
      (item.submissionGroup === undefined || /^[A-Za-z0-9_-]{16,128}$/.test(item.submissionGroup)) &&
      (item.chunkIndex === undefined || (Number.isSafeInteger(item.chunkIndex) && item.chunkIndex >= 1)) &&
      (item.chunkCount === undefined || (Number.isSafeInteger(item.chunkCount) && item.chunkCount >= 1))
    ).slice(0, 100);
  } catch { return []; }
}

function renderImportHistory() {
  const container = $("import-history");
  const history = readImportHistory();
  container.replaceChildren();
  if (!history.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = "No accepted batches recorded in this browser yet.";
    container.append(empty);
    return;
  }
  for (const item of history) {
    const row = document.createElement("article");
    row.className = "history-row";
    const details = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = item.submissionGroup
      ? "Submission " + item.submissionGroup.slice(0, 8) + " · chunk " +
        (item.chunkIndex || 1) + "/" + (item.chunkCount || 1)
      : item.batchId;
    const timestamp = document.createElement("small");
    timestamp.textContent = new Date(item.submittedAt).toLocaleString();
    details.append(title, timestamp);
    const meta = document.createElement("p");
    const first = Number.isSafeInteger(item.sourceIndexStart) ? item.sourceIndexStart : 1;
    const last = Number.isSafeInteger(item.indexedItems) ? first + item.indexedItems - 1 : first;
    meta.textContent = item.lineCount.toLocaleString() + " source lines · indexes #" +
      first.toLocaleString() + "–" + last.toLocaleString() + " · SHA-256 " + item.sha256Prefix;
    const view = document.createElement("button");
    view.type = "button";
    view.className = "button button-secondary history-view-button";
    view.textContent = "View results";
    view.dataset.batchId = item.batchId;
    row.append(details, meta, view);
    container.append(row);
  }
}

function renderBatchResult(data) {
  const container = $("batch-results");
  container.replaceChildren();
  if (!data.available) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = "No applied result report is available for this batch yet. Dry-run results are shown in the GitHub Actions run summary.";
    container.append(empty);
    return;
  }

  const heading = document.createElement("div");
  heading.className = "batch-result-heading";
  const title = document.createElement("strong");
  title.textContent = data.batchId + " · " + data.batchStatus;
  const meta = document.createElement("small");
  meta.textContent = "Health run " + data.runId + " · " +
    (data.updatedAt ? new Date(data.updatedAt).toLocaleString() : "timestamp unavailable");
  heading.append(title, meta);
  container.append(heading);

  const table = document.createElement("div");
  table.className = "batch-result-table";
  const head = document.createElement("div");
  head.className = "batch-result-row batch-result-header";
  for (const label of ["Index", "Status", "Reason", "Entry counts"]) {
    const cell = document.createElement("span");
    cell.textContent = label;
    head.append(cell);
  }
  table.append(head);

  for (const item of data.items || []) {
    const row = document.createElement("div");
    row.className = "batch-result-row";
    const index = document.createElement("span");
    index.textContent = "#" + item.index;
    const status = document.createElement("span");
    status.textContent = item.status;
    status.className = "result-status result-status-" + item.status;
    const reason = document.createElement("span");
    reason.textContent = item.reasonCode || "—";
    const counts = document.createElement("span");
    const hasEntryCounts = item.totalEntries !== undefined ||
      item.channels !== undefined || item.vod !== undefined;
    const sampled = Number.isSafeInteger(item.sampledStreams) &&
      Number.isSafeInteger(item.samplePopulation) &&
      (item.sampledStreams > 0 || item.samplePopulation > 0)
      ? "Sampled " + item.sampledStreams + " of " +
        (item.samplePopulationComplete ? "" : "at least ") + item.samplePopulation +
        " eligible streams · " + (item.samplePassed ?? 0) + " passed · " +
        (item.sampleFailed ?? 0) + " failed · " +
        (item.sampleInconclusive ?? 0) + " inconclusive"
      : null;
    const entryCounts = hasEntryCounts
      ? "Total " + (item.totalEntries ?? "—") +
        " · Live " + (item.channels ?? "not classified") +
        " · VOD " + (item.vod ?? "not classified")
      : null;
    counts.textContent = [
      entryCounts,
      sampled,
      item.reused ? "Recent verified result reused" : null,
      item.inconclusive ? "Probe inconclusive; retry pending" : null
    ].filter(Boolean).join(" · ") || "—";
    row.append(index, status, reason, counts);
    table.append(row);
  }
  container.append(table);

  if (data.batchStatus === "invalid") {
    const note = document.createElement("p");
    note.className = "hint";
    note.textContent = "The batch failed structural validation before individual sources could be indexed.";
    container.append(note);
  }
  if (data.truncated) {
    const note = document.createElement("p");
    note.className = "hint";
    note.textContent = "The displayed item report was capped by the Worker response limit.";
    container.append(note);
  }
}
async function loadBatchResult(batchId) {
  const container = $("batch-results");
  container.replaceChildren();
  const loading = document.createElement("p");
  loading.className = "empty-state";
  loading.textContent = "Loading indexed health results…";
  container.append(loading);
  try {
    const data = await api("/api/health/batches/" + encodeURIComponent(batchId));
    renderBatchResult(data);
    switchView("import-history");
  } catch {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = "Batch results are unavailable. Check the intake connection and try again.";
    container.replaceChildren(empty);
  }
}
$("import-history").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-batch-id]");
  if (button) loadBatchResult(button.dataset.batchId);
});
function recordImport(result, chunk, submissionGroup, chunkCount, payloadHash) {
  const record = {
    batchId: result.batchId,
    submittedAt: new Date().toISOString(),
    lineCount: chunk.lineCount,
    sha256Prefix: String(payloadHash || result.sha256 || "").slice(0, 16),
    submissionGroup,
    chunkIndex: chunk.chunkIndex,
    chunkCount,
    sourceIndexStart: chunk.sourceIndexStart,
    indexedItems: chunk.indexedItems
  };
  const history = [
    record,
    ...readImportHistory().filter((item) => item.batchId !== record.batchId)
  ].slice(0, 100);
  try { localStorage.setItem(HISTORY_KEY, JSON.stringify(history)); } catch { /* Local history is optional. */ }
  renderImportHistory();
}

$("connect").addEventListener("click", async () => {
  const token = tokenInput.value.trim();
  if (!token) { setConnection(false, "Enter the private intake token."); return; }
  try {
    await api("/api/health/latest");
    const capabilities = await api("/api/intake/capabilities");
    if (!capabilities.limits || !Number.isSafeInteger(capabilities.limits.maxChunkBytes)) {
      throw new Error("intake_limits_unavailable");
    }
    intakeLimits = capabilities.limits;
    setConnection(true, "Connected · token held in tab memory");
    await refreshReport();
  } catch (error) {
    setConnection(false, error.message === "unauthorized" ? "Token rejected." : "Connection could not be verified.");
  }
});

playlistInput.addEventListener("input", () => { pendingSubmissionKey = null; renderPreview(); });
$("playlist-file").addEventListener("change", async (event) => {
  const file = event.target.files?.[0];
  if (!file) return;
  const fileBudget = intakeLimits?.maxSubmissionBytes ?? 32 * 1024 * 1024;
  if (file.size > fileBudget) {
    $("submit-status").textContent = "File is larger than the current " +
      (fileBudget / (1024 * 1024)).toFixed(0) +
      " MiB per-submission safety budget. Split it into separate submissions; nothing was uploaded.";
    $("submit-status").classList.add("error");
    return;
  }
  playlistInput.value = await file.text();
  $("file-name").textContent = file.name;
  pendingSubmissionKey = null;
  renderPreview();
});

$("submit").addEventListener("click", async () => {
  if (!connected || !currentPreview?.valid) return;
  submitButton.disabled = true;
  submitButton.textContent = "Submitting…";
  $("submit-status").classList.remove("error");
  try {
    const rawText = playlistInput.value;
    const chunks = splitSubmissionIntoChunks(rawText, intakeLimits || {});
    pendingSubmissionKey ||= crypto.randomUUID();
    const submissionGroup = pendingSubmissionKey;
    const history = readImportHistory();

    for (let index = 0; index < chunks.length; index++) {
      const chunk = chunks[index];
      const payload = new TextEncoder().encode(chunk.payload);
      const payloadHash = await sha256Hex(payload);
      const previouslyAccepted = history.find((item) =>
        item.submissionGroup === submissionGroup &&
        item.chunkIndex === chunk.chunkIndex &&
        item.chunkCount === chunks.length &&
        item.sha256Prefix === payloadHash.slice(0, 16)
      );
      if (previouslyAccepted) {
        $("submit-status").textContent = "Resuming submission · chunk " +
          (index + 1) + " of " + chunks.length + " already has a local accepted receipt.";
        continue;
      }

      const metadata = {
        submissionKey: submissionGroup + "-c" + chunk.chunkIndex,
        submissionGroup,
        chunkIndex: chunk.chunkIndex,
        chunkCount: chunks.length,
        sourceIndexStart: chunk.sourceIndexStart,
        indexedItems: chunk.indexedItems,
        payloadBytes: payload.byteLength,
        lineCount: chunk.lineCount,
        sha256: payloadHash
      };
      $("submit-status").textContent = "Uploading chunk " + (index + 1) +
        " of " + chunks.length + " · original indexes #" +
        chunk.sourceIndexStart.toLocaleString() + "–" +
        (chunk.sourceIndexStart + chunk.indexedItems - 1).toLocaleString() + "…";

      const prepared = await api("/api/batches/prepare", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(metadata)
      });

      // The browser sends the raw chunk directly to its exact, short-lived R2 URL.
      const uploaded = await fetch(prepared.uploadUrl, {
        method: "PUT",
        mode: "cors",
        cache: "no-store",
        headers: {
          "content-type": prepared.contentType,
          "x-amz-meta-sha256": payloadHash
        },
        body: payload
      });
      if (!uploaded.ok) throw new Error("direct_upload_failed");

      const committed = await api("/api/batches/commit", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-teclosync-batch-id": prepared.batchId
        },
        body: JSON.stringify(metadata)
      });
      recordImport(committed, chunk, submissionGroup, chunks.length, payloadHash);
      history.push({
        batchId: committed.batchId,
        submissionGroup,
        chunkIndex: chunk.chunkIndex,
        chunkCount: chunks.length,
        sha256Prefix: payloadHash.slice(0, 16)
      });
    }

    $("submit-status").textContent = "Accepted · " + chunks.length +
      " chunk(s) · " + currentPreview.unique.toLocaleString() +
      " unique playlist source(s) · original indexes preserved across chunks.";
    playlistInput.value = "";
    $("playlist-file").value = "";
    $("file-name").textContent = "or paste URLs below";
    pendingSubmissionKey = null;
    renderPreview();
    await refreshReport();
  } catch (error) {
    $("submit-status").textContent = error.message === "unauthorized"
      ? "Token rejected. Check the intake token."
      : "Submission stopped. Any completed chunks remain accepted; the same submission group is retained for retry. Check Import History before retrying.";
    $("submit-status").classList.add("error");
  } finally {
    submitButton.textContent = "Submit batch ↗";
    renderPreview();
  }
});

$("refresh-report").addEventListener("click", refreshReport);
$("refresh-catalogue").addEventListener("click", refreshCatalogue);

switchView("overview");
renderPreview();
renderImportHistory();
refreshCatalogue();
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
