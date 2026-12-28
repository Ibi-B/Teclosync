const $ = (id) => document.getElementById(id);
const tokenInput = $("token");
const playlistInput = $("playlist-input");
const submitButton = $("submit");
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
  let message = "Add a URL list to see the validation preview. URL credentials are never displayed here.";
  if (p.playlistBody) message = "This looks like the contents of an M3U channel playlist. Submit playlist source URLs instead, one per line.";
  else if (p.lines > 5000) message = "This batch exceeds the 5,000-line limit.";
  else if (p.bytes > 2_000_000) message = "This batch exceeds the 2 MB limit.";
  else if (text.trim() && p.lines === 0) message = "No playlist URL lines found.";
  else if (text.trim()) message = p.unique + " unique HTTP(S) URL(s) detected. " + p.badLines + " other non-comment line(s) will be counted and ignored by the health parser. Credentials are not copied into previews or reports.";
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
async function refreshReport() {
  if (!connected) {
    $("report-state").textContent = "Connect first to load the private health report.";
    return;
  }
  $("report-state").textContent = "Loading latest report…";
  try {
    const data = await api("/api/health/latest");
    const report = $("report");
    report.replaceChildren();
    if (!data.available) {
      const empty = document.createElement("div");
      empty.className = "report-empty";
      empty.textContent = "No applied health report is available yet.";
      report.append(empty);
      $("report-state").textContent = data.message || "No report available.";
      return;
    }
    const fields = [
      ["Added", "added"], ["Healthy", "ok"], ["Failed", "failed"], ["Checked", "checked"],
      ["Deferred", "deferred"], ["Skipped duplicates", "skippedDuplicates"],
      ["Invalid batches", "invalidBatches"], ["Active sources", "active"]
    ];
    for (const [label, key] of fields) report.append(metric(label, data.summary?.[key]));
    $("report-state").textContent = "Latest applied run · " + data.runId;
    $("report-meta").textContent = "Counts-only report · " + (data.updatedAt ? new Date(data.updatedAt).toLocaleString() : "timestamp unavailable") + " · dryRun=" + data.dryRun;
  } catch (error) {
    $("report-state").textContent = error.message === "unauthorized" ? "Token rejected. Check the intake token." : "Could not load the latest report.";
    const empty = document.createElement("div");
    empty.className = "report-empty";
    empty.textContent = "Health report unavailable.";
    $("report").replaceChildren(empty);
  }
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
    $("submit-status").textContent = "Accepted · batch " + result.batchId + " · " + result.lineCount.toLocaleString() + " lines · SHA-256 " + result.sha256.slice(0, 16) + "…";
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
renderPreview();
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
