import {
  PUBLIC_CATALOGUE_INDEX_URL,
  renderPublishedPlaylists
} from "/catalogue.js";

const $ = (id) => document.getElementById(id);
const tokenInput = $("token");
const playlistInput = $("playlist-input");
const submitButton = $("submit");
const HISTORY_KEY = "teclosync.intake.history.v1";
let connected = false;
let pendingSubmissionKey = null;
let currentPreview = null;

function cleanLine(value) {
  return value.replace(/^[ \t\r\n\uFEFF]+|[ \t\r\n\uFEFF]+$/g, "");
}
function extractUrls(line) {
  const matches = line.match(/https?:\/\/[^\s<>"'\[\]()]+/gi) || [];
  return matches.map((value) => value.replace(/[.,;:!?]+$/g, "")).filter((value) => {
    try {
      const parsed = new URL(value);
      return ["http:", "https:"].includes(parsed.protocol) && Boolean(parsed.hostname);
    } catch { return false; }
  });
}
function previewText(text) {
  const rawBytes = new TextEncoder().encode(text).byteLength;
  const lines = text.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/).map(cleanLine);
  const meaningful = lines.filter((line) => line && !line.startsWith("#"));
  const playlistBody = lines.some((line) => line.toUpperCase().startsWith("#EXT"));
  const urls = [];
  let badLines = 0;
  for (const line of meaningful) {
    const found = extractUrls(line);
    if (!found.length) badLines++;
    urls.push(...found);
  }
  const unique = [...new Set(urls)];
  return {
    lines: meaningful.length, urls: urls.length, unique: unique.length,
    duplicates: urls.length - unique.length, badLines, bytes: rawBytes, playlistBody,
    valid: !playlistBody && meaningful.length > 0 && meaningful.length <= 5000 && rawBytes <= 2_000_000
  };
}
function renderPreview() {
  const text = playlistInput.value;
  currentPreview = previewText(text);
  const p = currentPreview;
  $("stat-lines").textContent = p.lines.toLocaleString();
  $("stat-urls").textContent = p.unique.toLocaleString();
  $("stat-duplicates").textContent = p.duplicates.toLocaleString();
  $("stat-bad").textContent = p.badLines.toLocaleString();
  $("byte-count").textContent = p.bytes.toLocaleString() + " bytes";
  $("preview").classList.toggle("invalid", Boolean(text) && !p.valid);
  $("preview-state").textContent = !text.trim() ? "WAITING FOR INPUT" : p.playlistBody ? "M3U BODY DETECTED" : p.valid ? "READY TO SUBMIT" : "CHECK INPUT";
  let message = "Add a URL list to see the validation preview. Credentials are never displayed here.";
  if (p.playlistBody) message = "This looks like the contents of an M3U channel playlist. Submit playlist source URLs instead, one per line.";
  else if (p.lines > 5000) message = "This batch exceeds the 5,000-line limit.";
  else if (p.bytes > 2_000_000) message = "This batch exceeds the 2 MB limit.";
  else if (text.trim() && p.lines === 0) message = "No playlist URL lines found.";
  else if (text.trim()) message = p.unique + " unique HTTP(S) URL(s) detected. " + p.badLines + " other non-comment line(s) will be counted and ignored by the health parser. Credentials are not included in previews.";
  $("preview-message").textContent = message;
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
    // This is a browser-side read of the public, published index. The Worker
    // has no catalogue route and never reads the private health manifest.
    const response = await fetch(PUBLIC_CATALOGUE_INDEX_URL, { cache: "no-store", mode: "cors" });
    if (!response.ok) throw new Error("public_index_unavailable");
    const catalogue = await response.json();
    const model = renderPublishedPlaylists($("published-playlists"), catalogue, document);
    if (!model) throw new Error("invalid_public_index");
    setOverviewMetric("overview-playlists", model.playlistCount);
    $("overview-catalogue-state").textContent = "Public release " + model.releaseId;
    $("catalogue-meta").textContent = "Release " + model.releaseId + " · " + model.channelCount.toLocaleString() +
      " published channels · generated " + model.generatedAt + " · links are taken from the public index.";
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
    ["Invalid batches", "invalidBatches"], ["Active sources", "active"]
  ];
  for (const [label, key] of fields) report.append(metric(label, summary[key]));
  $("report-state").textContent = "Latest applied run · " + data.runId;
  $("report-meta").textContent = "Counts-only report · " +
    (data.updatedAt ? new Date(data.updatedAt).toLocaleString() : "timestamp unavailable") +
    " · " + (data.dryRun ? "dry run" : "applied");
  setOverviewMetric("overview-active", summary.active);
  setOverviewMetric("overview-healthy", summary.ok);
  setOverviewMetric("overview-failed", summary.failed);
}
async function refreshReport() {
  if (!connected) {
    $("report-state").textContent = "Connect in Add Playlists to load the private health report.";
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
      item.lineCount >= 0 && typeof item.sha256Prefix === "string" && /^[a-f0-9]{16}$/.test(item.sha256Prefix)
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
    title.textContent = item.batchId;
    const timestamp = document.createElement("small");
    timestamp.textContent = new Date(item.submittedAt).toLocaleString();
    details.append(title, timestamp);
    const meta = document.createElement("p");
    meta.textContent = item.lineCount.toLocaleString() + " source lines accepted · SHA-256 " + item.sha256Prefix;
    row.append(details, meta);
    container.append(row);
  }
}
function recordImport(result) {
  const record = {
    batchId: result.batchId,
    submittedAt: new Date().toISOString(),
    lineCount: result.lineCount,
    sha256Prefix: String(result.sha256 || "").slice(0, 16)
  };
  const history = [record, ...readImportHistory()].slice(0, 100);
  try { localStorage.setItem(HISTORY_KEY, JSON.stringify(history)); } catch { /* Local history is optional. */ }
  renderImportHistory();
}

$("connect").addEventListener("click", async () => {
  const token = tokenInput.value.trim();
  if (!token) { setConnection(false, "Enter the private intake token."); return; }
  try {
    await api("/api/health/latest");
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
  if (file.size > 2_000_000) {
    $("submit-status").textContent = "File exceeds the 2 MB limit.";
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
  $("submit-status").textContent = "Uploading the batch and its commit marker…";
  try {
    pendingSubmissionKey ||= crypto.randomUUID();
    const result = await api("/api/batches", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ submissionKey: pendingSubmissionKey, text: playlistInput.value })
    });
    $("submit-status").textContent = "Accepted · batch " + result.batchId + " · " +
      result.lineCount.toLocaleString() + " lines · SHA-256 " + result.sha256.slice(0, 16) + "…";
    recordImport(result);
    playlistInput.value = "";
    $("playlist-file").value = "";
    $("file-name").textContent = "or paste URLs below";
    pendingSubmissionKey = null;
    renderPreview();
    await refreshReport();
  } catch (error) {
    $("submit-status").textContent = error.message === "playlist_body"
      ? "M3U channel contents are not accepted here. Submit playlist source URLs."
      : "Submission failed. Correct the input or retry; the same batch key is retained for safe retries.";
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
