const encoder = new TextEncoder();
const MAX_BYTES = 2_000_000;
const MAX_LINES = 5_000;
const MAX_CHUNK_BYTES = 1_750_000;
const MAX_CHUNK_LINES = 4_500;
const MAX_CHUNK_ITEMS = 9_000;
const MAX_SUBMISSION_BYTES = 32 * 1024 * 1024;
const MAX_SUBMISSION_CHUNKS = 18;
const PRESIGN_SECONDS = 300;
const INTAKE_LIMITS = Object.freeze({
  maxChunkBytes: MAX_CHUNK_BYTES,
  maxChunkLines: MAX_CHUNK_LINES,
  maxChunkItems: MAX_CHUNK_ITEMS,
  maxSubmissionBytes: MAX_SUBMISSION_BYTES,
  maxChunks: MAX_SUBMISSION_CHUNKS,
  previewItems: 200
});
const MAX_BATCH_RESULT_ITEMS = 10_000;
const DEFAULT_PREFIX = "telclosync/health";
const DEFAULT_PRODUCTION_PREFIX = "telclosync/state";
const DEFAULT_BUCKET = "telclosync-state-store";
const SUMMARY_FIELDS = [
  "batches", "invalidBatches", "uncommitted", "added", "skippedDuplicates",
  "badLines", "checked", "skipped", "deferred", "ok", "failed", "errors",
  "purged", "active", "reused", "inconclusive", "rateLimited"
];
const RESULT_STATUSES = new Set(["healthy", "failed", "duplicate", "invalid", "deferred"]);
const REASON_CODES = new Set([
  "no_valid_url", "duplicate_in_batch", "already_tracked", "time_budget",
  "xtream_auth_failed", "fetch_failed", "invalid_content", "empty_playlist",
  "no_live_entries", "scan_limited", "sample_failed", "probe_error",
  "invalid_batch", "batch_not_found", "rate_limited"
]);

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

function hex(bytes) {
  return [...new Uint8Array(bytes)].map((value) => value.toString(16).padStart(2, "0")).join("");
}
async function sha256(value) {
  return hex(await crypto.subtle.digest("SHA-256", value));
}
async function hmac(key, value) {
  const imported = await crypto.subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await crypto.subtle.sign("HMAC", imported, encoder.encode(value)));
}
function awsEncode(value) {
  return encodeURIComponent(value).replace(/[!'()*]/g, (char) =>
    "%" + char.charCodeAt(0).toString(16).toUpperCase()
  );
}
function canonicalQuery(params) {
  return [...params.entries()]
    .map(([key, value]) => [awsEncode(key), awsEncode(value)])
    .sort((a, b) => a[0].localeCompare(b[0]) || a[1].localeCompare(b[1]))
    .map(([key, value]) => key + "=" + value)
    .join("&");
}

function healthPrefix(env) {
  const prefix = String(env.HEALTH_PREFIX || "").trim().replace(/^\/+|\/+$/g, "") || DEFAULT_PREFIX;
  const production = String(env.PRODUCTION_PREFIX || "").trim().replace(/^\/+|\/+$/g, "") || DEFAULT_PRODUCTION_PREFIX;
  if (!prefix || prefix === production || prefix.startsWith(production + "/") || production.startsWith(prefix + "/")) {
    throw new Error("unsafe_health_prefix");
  }
  return prefix;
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

async function parseMetadataRequest(request) {
  const declared = Number(request.headers.get("content-length") || 0);
  if (declared > 8192) return { error: "request_too_large" };
  let input;
  try { input = await request.json(); } catch { return { error: "invalid_json" }; }
  const optional = ["submissionGroup", "chunkIndex", "chunkCount", "sourceIndexStart", "indexedItems"];
  if (!input || typeof input !== "object" ||
      Object.keys(input).some((key) => !["submissionKey", "payloadBytes", "lineCount", "sha256", ...optional].includes(key)) ||
      typeof input.submissionKey !== "string" ||
      !/^[A-Za-z0-9_-]{16,128}$/.test(input.submissionKey) ||
      !Number.isSafeInteger(input.payloadBytes) || input.payloadBytes < 1 || input.payloadBytes > MAX_BYTES ||
      !Number.isSafeInteger(input.lineCount) || input.lineCount < 1 || input.lineCount > MAX_LINES ||
      typeof input.sha256 !== "string" || !/^[a-f0-9]{64}$/.test(input.sha256)) {
    return { error: "invalid_metadata" };
  }

  const isChunked = optional.some((field) => input[field] !== undefined);
  if (isChunked) {
    if (typeof input.submissionGroup !== "string" ||
        !/^[A-Za-z0-9_-]{16,128}$/.test(input.submissionGroup) ||
        !Number.isSafeInteger(input.chunkIndex) || input.chunkIndex < 1 ||
        !Number.isSafeInteger(input.chunkCount) || input.chunkCount < 1 ||
        input.chunkCount > MAX_SUBMISSION_CHUNKS || input.chunkIndex > input.chunkCount ||
        !Number.isSafeInteger(input.sourceIndexStart) || input.sourceIndexStart < 1 ||
        !Number.isSafeInteger(input.indexedItems) || input.indexedItems < 1 ||
        input.indexedItems > MAX_CHUNK_ITEMS ||
        input.sourceIndexStart > Number.MAX_SAFE_INTEGER - input.indexedItems ||
        input.payloadBytes > MAX_CHUNK_BYTES || input.lineCount > MAX_CHUNK_LINES) {
      return { error: "intake_chunk_limit_exceeded" };
    }
  }

  return {
    submissionKey: input.submissionKey,
    payloadBytes: input.payloadBytes,
    lineCount: input.lineCount,
    sha256: input.sha256,
    ...(isChunked ? {
      submissionGroup: input.submissionGroup,
      chunkIndex: input.chunkIndex,
      chunkCount: input.chunkCount,
      sourceIndexStart: input.sourceIndexStart,
      indexedItems: input.indexedItems
    } : {})
  };
}

async function batchIdentity(metadata) {
  const digest = await sha256(encoder.encode(metadata.submissionKey + "\n" + metadata.sha256));
  return "h0-" + digest.slice(0, 32);
}

async function presignedPutUrl(env, objectKey, metadataSha256) {
  const accountId = String(env.R2_ACCOUNT_ID || "").trim();
  const accessKeyId = String(env.R2_ACCESS_KEY_ID || "").trim();
  const secretAccessKey = env.R2_SECRET_ACCESS_KEY;
  if (!accountId || !/^[a-f0-9]{32}$/i.test(accountId) ||
      !accessKeyId || typeof secretAccessKey !== "string" || !secretAccessKey ||
      typeof metadataSha256 !== "string" || !/^[a-f0-9]{64}$/.test(metadataSha256)) {
    throw new Error("r2_signing_not_configured");
  }

  const bucket = String(env.R2_BUCKET_NAME || DEFAULT_BUCKET);
  const host = bucket + "." + accountId + ".r2.cloudflarestorage.com";
  const canonicalUri = "/" + objectKey.split("/").map(awsEncode).join("/");
  const contentType = "text/plain; charset=utf-8";
  const metadataHeader = "x-amz-meta-sha256";
  const signedHeaders = "content-type;host;x-amz-meta-sha256";
  const canonicalHeaders =
    "content-type:" + contentType + "\n" +
    "host:" + host + "\n" +
    metadataHeader + ":" + metadataSha256 + "\n";
  const now = new Date();
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, "");
  const dateStamp = amzDate.slice(0, 8);
  const scope = dateStamp + "/auto/s3/aws4_request";
  const params = new URLSearchParams([
    ["X-Amz-Algorithm", "AWS4-HMAC-SHA256"],
    ["X-Amz-Credential", accessKeyId + "/" + scope],
    ["X-Amz-Date", amzDate],
    ["X-Amz-Expires", String(PRESIGN_SECONDS)],
    ["X-Amz-SignedHeaders", signedHeaders],
    ["X-Amz-Content-Sha256", "UNSIGNED-PAYLOAD"]
  ]);
  const query = canonicalQuery(params);
  const canonicalRequest = [
    "PUT",
    canonicalUri,
    query,
    canonicalHeaders,
    signedHeaders,
    "UNSIGNED-PAYLOAD"
  ].join("\n");
  const stringToSign = [
    "AWS4-HMAC-SHA256",
    amzDate,
    scope,
    await sha256(encoder.encode(canonicalRequest))
  ].join("\n");

  const kDate = await hmac(encoder.encode("AWS4" + secretAccessKey), dateStamp);
  const kRegion = await hmac(kDate, "auto");
  const kService = await hmac(kRegion, "s3");
  const kSigning = await hmac(kService, "aws4_request");
  const signature = hex(await hmac(kSigning, stringToSign));
  return "https://" + host + canonicalUri + "?" + query + "&X-Amz-Signature=" + signature;
}

async function prepareBatch(request, env) {
  const auth = await authorized(request, env);
  if (auth === "not_configured") return json({ error: "intake_not_configured" }, 503);
  if (!auth) return json({ error: "unauthorized" }, 401);
  const metadata = await parseMetadataRequest(request);
  if (metadata.error) return json({ error: metadata.error }, 400);

  let prefix;
  try { prefix = healthPrefix(env); } catch { return json({ error: "unsafe_health_prefix" }, 500); }
  const batchId = await batchIdentity(metadata);
  try {
    const uploadUrl = await presignedPutUrl(
      env,
      prefix + "/incoming/" + batchId + ".txt",
      metadata.sha256
    );
    return json({
      ok: true,
      batchId,
      uploadUrl,
      uploadMethod: "PUT",
      uploadExpiresIn: PRESIGN_SECONDS,
      contentType: "text/plain; charset=utf-8",
      metadataHeader: "x-amz-meta-sha256"
    });
  } catch {
    return json({ error: "upload_signing_not_configured" }, 503);
  }
}

async function commitBatch(request, env) {
  const auth = await authorized(request, env);
  if (auth === "not_configured") return json({ error: "intake_not_configured" }, 503);
  if (!auth) return json({ error: "unauthorized" }, 401);
  if (!env.HEALTH_BUCKET) return json({ error: "storage_not_configured" }, 503);
  const metadata = await parseMetadataRequest(request);
  if (metadata.error) return json({ error: metadata.error }, 400);
  const batchId = await batchIdentity(metadata);
  if (typeof (await request.headers.get("x-teclosync-batch-id")) === "string" &&
      request.headers.get("x-teclosync-batch-id") !== batchId) {
    return json({ error: "batch_id_mismatch" }, 400);
  }

  let prefix;
  try { prefix = healthPrefix(env); } catch { return json({ error: "unsafe_health_prefix" }, 500); }
  const base = prefix + "/incoming/" + batchId;
  const marker = {
    schema: 1,
    batchId,
    count: metadata.lineCount,
    sha256: metadata.sha256,
    ...(metadata.submissionGroup ? {
      submissionGroup: metadata.submissionGroup,
      chunkIndex: metadata.chunkIndex,
      chunkCount: metadata.chunkCount,
      sourceIndexStart: metadata.sourceIndexStart,
      indexedItems: metadata.indexedItems,
      payloadBytes: metadata.payloadBytes
    } : {})
  };
  try {
    // The browser has already uploaded the raw .txt directly to R2 using a
    // short-lived, exact-key presigned PUT URL. The Worker never reads it.
    // This small metadata object is written last and acts as the commit marker.
    await env.HEALTH_BUCKET.put(base + ".meta.json", JSON.stringify(marker), {
      httpMetadata: { contentType: "application/json; charset=utf-8" }
    });
  } catch {
    return json({ error: "commit_marker_write_failed" }, 502);
  }
  return json({ ok: true, batchId, lineCount: metadata.lineCount, payloadBytes: metadata.payloadBytes, sha256: metadata.sha256 }, 201);
}

function safeBatchResult(report, requestedBatchId) {
  if (!report || report.schema !== 1 || report.batchId !== requestedBatchId) return null;
  if (typeof report.runId !== "string" || !/^[A-Za-z0-9_-]{1,120}$/.test(report.runId)) return null;
  const batchStatus = report.batchStatus === "processed" || report.batchStatus === "invalid"
    ? report.batchStatus : "unknown";
  const items = [];
  if (Array.isArray(report.items)) {
    for (const item of report.items.slice(0, MAX_BATCH_RESULT_ITEMS)) {
      if (!item || !Number.isSafeInteger(item.index) || item.index < 1 ||
          !RESULT_STATUSES.has(item.status)) continue;
      const clean = {
        index: item.index,
        status: item.status,
        reasonCode: REASON_CODES.has(item.reasonCode) ? item.reasonCode : null
      };
      for (const [source, target] of [
        ["totalEntries", "totalEntries"], ["channels", "channels"], ["vod", "vod"],
        ["sampledStreams", "sampledStreams"], ["samplePopulation", "samplePopulation"],
        ["samplePassed", "samplePassed"], ["sampleFailed", "sampleFailed"],
        ["sampleInconclusive", "sampleInconclusive"], ["sampleRequired", "sampleRequired"]
      ]) {
        if (Number.isSafeInteger(item[source]) && item[source] >= 0) clean[target] = item[source];
      }
      if (item.samplePopulationComplete === true) clean.samplePopulationComplete = true;
      if (item.inconclusive === true) clean.inconclusive = true;
      if (item.reused === true) clean.reused = true;
      items.push(clean);
    }
  }
  return {
    available: true,
    batchId: requestedBatchId,
    runId: report.runId,
    updatedAt: typeof report.updatedAt === "string" ? report.updatedAt : null,
    batchStatus,
    reasonCode: REASON_CODES.has(report.reasonCode) ? report.reasonCode : null,
    truncated: Array.isArray(report.items) && report.items.length > MAX_BATCH_RESULT_ITEMS,
    items
  };
}

async function intakeCapabilities(request, env) {
  const auth = await authorized(request, env);
  if (auth === "not_configured") return json({ error: "intake_not_configured" }, 503);
  if (!auth) return json({ error: "unauthorized" }, 401);
  return json({ limits: INTAKE_LIMITS });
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

async function batchHealth(request, env, batchId) {
  const auth = await authorized(request, env);
  if (auth === "not_configured") return json({ error: "intake_not_configured" }, 503);
  if (!auth) return json({ error: "unauthorized" }, 401);
  if (!env.HEALTH_BUCKET) return json({ error: "storage_not_configured" }, 503);
  if (!/^h0-[a-f0-9]{32}$/.test(batchId)) return json({ error: "invalid_batch_id" }, 400);
  let prefix;
  try { prefix = healthPrefix(env); } catch { return json({ error: "unsafe_health_prefix" }, 500); }

  try {
    const object = await env.HEALTH_BUCKET.get(prefix + "/reports/batches/" + batchId + ".json");
    if (!object) return json({ available: false, batchId }, 200);
    const report = await object.json();
    const safe = safeBatchResult(report, batchId);
    if (!safe) return json({ error: "invalid_batch_report" }, 502);
    return json(safe);
  } catch {
    return json({ error: "batch_report_unavailable" }, 502);
  }
}

export async function handleRequest(request, env) {
  const url = new URL(request.url);
  if (url.pathname === "/api/intake/capabilities" && request.method === "GET") return intakeCapabilities(request, env);
  if (url.pathname === "/api/batches/prepare" && request.method === "POST") return prepareBatch(request, env);
  if (url.pathname === "/api/batches/commit" && request.method === "POST") return commitBatch(request, env);
  if (url.pathname === "/api/health/latest" && request.method === "GET") return latestHealth(request, env);
  const batchMatch = /^\/api\/health\/batches\/([^/]+)$/.exec(url.pathname);
  if (batchMatch && request.method === "GET") return batchHealth(request, env, batchMatch[1]);
  if (url.pathname.startsWith("/api/")) return json({ error: "not_found" }, 404);
  if (request.method !== "GET" && request.method !== "HEAD") return json({ error: "method_not_allowed" }, 405);
  if (!env.ASSETS) return json({ error: "assets_not_configured" }, 503);
  return env.ASSETS.fetch(request);
}

export default { fetch: handleRequest };
