const encoder = new TextEncoder();
const MAX_BYTES = 2_000_000;
const MAX_REQUEST_BYTES = MAX_BYTES * 2 + 16_384;
const MAX_LINES = 5_000;
const DEFAULT_PREFIX = "telclosync/health";
const DEFAULT_PRODUCTION_PREFIX = "telclosync/state";
const SUMMARY_FIELDS = [
  "batches", "invalidBatches", "uncommitted", "added", "skippedDuplicates",
  "badLines", "checked", "skipped", "deferred", "ok", "failed", "errors",
  "purged", "active"
];

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      "x-content-type-options": "nosniff"
    }
  });
}

function cleanLine(line) {
  return line.replace(/^[ \t\r\n\uFEFF]+|[ \t\r\n\uFEFF]+$/g, "");
}

function countLines(text) {
  const lines = text.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/).map(cleanLine);
  if (lines.some((line) => line.toUpperCase().startsWith("#EXT"))) return { error: "playlist_body" };
  const meaningful = lines.filter((line) => line && !line.startsWith("#"));
  if (meaningful.length > MAX_LINES) return { error: "too_many_lines" };
  return { count: meaningful.length };
}

function hex(bytes) {
  return [...new Uint8Array(bytes)].map((value) => value.toString(16).padStart(2, "0")).join("");
}

async function sha256(value) {
  return hex(await crypto.subtle.digest("SHA-256", value));
}

async function authorized(request, env) {
  const expected = env.INTAKE_TOKEN;
  if (typeof expected !== "string" || expected.length < 24) return "not_configured";
  const header = request.headers.get("authorization") || "";
  const match = /^Bearer ([^\s]+)$/.exec(header);
  if (!match) return false;
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(match[1])),
    crypto.subtle.digest("SHA-256", encoder.encode(expected))
  ]);
  const left = new Uint8Array(a);
  const right = new Uint8Array(b);
  let diff = 0;
  for (let i = 0; i < left.length; i++) diff |= left[i] ^ right[i];
  return diff === 0;
}

function healthPrefix(env) {
  const prefix = String(env.HEALTH_PREFIX || "").trim().replace(/^\/+|\/+$/g, "") || DEFAULT_PREFIX;
  const production = String(env.PRODUCTION_PREFIX || "").trim().replace(/^\/+|\/+$/g, "") || DEFAULT_PRODUCTION_PREFIX;
  if (!prefix || prefix === production || prefix.startsWith(production + "/") || production.startsWith(prefix + "/")) {
    throw new Error("unsafe_health_prefix");
  }
  return prefix;
}

async function submitBatch(request, env) {
  const auth = await authorized(request, env);
  if (auth === "not_configured") return json({ error: "intake_not_configured" }, 503);
  if (!auth) return json({ error: "unauthorized" }, 401);
  if (!env.HEALTH_BUCKET) return json({ error: "storage_not_configured" }, 503);

  const declared = Number(request.headers.get("content-length") || 0);
  if (declared > MAX_REQUEST_BYTES) return json({ error: "request_too_large" }, 413);
  let raw;
  try { raw = await request.text(); } catch { return json({ error: "invalid_request" }, 400); }
  if (encoder.encode(raw).byteLength > MAX_REQUEST_BYTES) return json({ error: "request_too_large" }, 413);

  let input;
  try { input = JSON.parse(raw); } catch { return json({ error: "invalid_json" }, 400); }
  if (!input || typeof input !== "object" || typeof input.text !== "string" ||
      typeof input.submissionKey !== "string" || !/^[A-Za-z0-9_-]{16,128}$/.test(input.submissionKey)) {
    return json({ error: "invalid_payload" }, 400);
  }

  const payload = encoder.encode(input.text);
  if (payload.byteLength === 0) return json({ error: "empty_payload" }, 400);
  if (payload.byteLength > MAX_BYTES) return json({ error: "payload_too_large" }, 413);
  const lineInfo = countLines(input.text);
  if (lineInfo.error) return json({ error: lineInfo.error }, 400);
  if (lineInfo.count === 0) return json({ error: "no_playlist_urls" }, 400);

  const payloadHash = await sha256(payload);
  const batchDigest = await sha256(encoder.encode(input.submissionKey + "\n" + payloadHash));
  const batchId = "h0-" + batchDigest.slice(0, 32);
  let prefix;
  try { prefix = healthPrefix(env); } catch { return json({ error: "unsafe_health_prefix" }, 500); }
  const base = prefix + "/incoming/" + batchId;
  const metadata = { schema: 1, batchId, count: lineInfo.count, sha256: payloadHash };

  try {
    await env.HEALTH_BUCKET.put(base + ".txt", payload, {
      httpMetadata: { contentType: "text/plain; charset=utf-8" },
      customMetadata: { sha256: payloadHash }
    });
    await env.HEALTH_BUCKET.put(base + ".meta.json", JSON.stringify(metadata), {
      httpMetadata: { contentType: "application/json; charset=utf-8" }
    });
  } catch {
    return json({ error: "storage_write_failed" }, 502);
  }
  return json({ ok: true, batchId, lineCount: lineInfo.count, payloadBytes: payload.byteLength, sha256: payloadHash }, 201);
}

async function latestHealth(request, env) {
  const auth = await authorized(request, env);
  if (auth === "not_configured") return json({ error: "intake_not_configured" }, 503);
  if (!auth) return json({ error: "unauthorized" }, 401);
  if (!env.HEALTH_BUCKET) return json({ error: "storage_not_configured" }, 503);
  let prefix;
  try { prefix = healthPrefix(env); } catch { return json({ error: "unsafe_health_prefix" }, 500); }

  try {
    const pointerObject = await env.HEALTH_BUCKET.get(prefix + "/reports/current.json");
    if (!pointerObject) return json({ available: false, message: "No applied health report is available yet." }, 200);
    const pointer = await pointerObject.json();
    if (!pointer || typeof pointer.runId !== "string" || !/^[A-Za-z0-9_-]{1,120}$/.test(pointer.runId)) {
      return json({ error: "invalid_report_pointer" }, 502);
    }
    const reportObject = await env.HEALTH_BUCKET.get(prefix + "/reports/" + pointer.runId + ".json");
    if (!reportObject) return json({ error: "report_missing" }, 502);
    const report = await reportObject.json();
    const summary = {};
    for (const field of SUMMARY_FIELDS) {
      const value = report[field];
      if (Number.isFinite(value) && value >= 0) summary[field] = value;
    }
    return json({
      available: true,
      runId: pointer.runId,
      updatedAt: pointer.updatedAt || null,
      dryRun: report.dryRun === true,
      summary
    });
  } catch {
    return json({ error: "report_unavailable" }, 502);
  }
}

export async function handleRequest(request, env) {
  const url = new URL(request.url);
  if (url.pathname === "/api/batches" && request.method === "POST") return submitBatch(request, env);
  if (url.pathname === "/api/health/latest" && request.method === "GET") return latestHealth(request, env);
  if (url.pathname.startsWith("/api/")) return json({ error: "not_found" }, 404);
  if (request.method !== "GET" && request.method !== "HEAD") return json({ error: "method_not_allowed" }, 405);
  if (!env.ASSETS) return json({ error: "assets_not_configured" }, 503);
  return env.ASSETS.fetch(request);
}

export default { fetch: handleRequest };
