import test from "node:test";
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { handleRequest } from "../src/worker.js";
if (!globalThis.crypto) globalThis.crypto = webcrypto;

class MemoryBucket {
  constructor() { this.objects = new Map(); this.putCalls = []; this.getCalls = []; }
  async put(key, value) {
    this.putCalls.push(key);
    const bytes = typeof value === "string" ? value : new TextDecoder().decode(value);
    this.objects.set(key, bytes);
  }
  async get(key) {
    this.getCalls.push(key);
    if (!this.objects.has(key)) return null;
    const value = this.objects.get(key);
    return { text: async () => value, json: async () => JSON.parse(value) };
  }
}
const TOKEN = "a-test-token-that-is-long-enough-123";
const ACCOUNT_ID = "a".repeat(32);
const env = () => ({
  INTAKE_TOKEN: TOKEN,
  HEALTH_PREFIX: "telclosync/health",
  PRODUCTION_PREFIX: "telclosync/state",
  R2_ACCOUNT_ID: ACCOUNT_ID,
  R2_ACCESS_KEY_ID: "TESTACCESSKEY",
  R2_SECRET_ACCESS_KEY: "a-test-r2-secret-that-is-not-real",
  R2_BUCKET_NAME: "telclosync-state-store",
  HEALTH_BUCKET: new MemoryBucket(),
  ASSETS: { fetch: async () => new Response("app") }
});
function request(path, body, method = "POST", token = TOKEN, extraHeaders = {}) {
  return new Request("https://intake.example" + path, {
    method,
    headers: {
      authorization: "Bearer " + token,
      "content-type": "application/json",
      ...extraHeaders
    },
    body: body === undefined ? undefined : JSON.stringify(body)
  });
}
async function sha256(value) {
  return [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)))]
    .map((byte) => byte.toString(16).padStart(2, "0")).join("");
}
async function metadata() {
  return {
    submissionKey: "client-key-1234567890",
    payloadBytes: 40,
    lineCount: 2,
    sha256: await sha256("opaque-payload-digest-fixture")
  };
}
async function expectedBatchId(value) {
  return "h0-" + (await sha256(value.submissionKey + "\n" + value.sha256)).slice(0, 32);
}

test("unauthenticated requests are rejected before storage", async () => {
  const bindings = env();
  const response = await handleRequest(request("/api/batches/prepare", await metadata(), "POST", "wrong"), bindings);
  assert.equal(response.status, 401);
  assert.equal(bindings.HEALTH_BUCKET.putCalls.length, 0);
  assert.equal(bindings.HEALTH_BUCKET.getCalls.length, 0);
});

test("prepare returns a short-lived single-object presigned upload without reading or writing R2", async () => {
  const bindings = env();
  const input = await metadata();
  const response = await handleRequest(request("/api/batches/prepare", input), bindings);
  const result = await response.json();
  const batchId = await expectedBatchId(input);
  assert.equal(response.status, 200);
  assert.equal(result.batchId, batchId);
  assert.equal(result.uploadMethod, "PUT");
  assert.equal(result.uploadExpiresIn, 300);
  assert.equal(result.contentType, "text/plain; charset=utf-8");
  const upload = new URL(result.uploadUrl);
  assert.equal(upload.hostname, "telclosync-state-store." + ACCOUNT_ID + ".r2.cloudflarestorage.com");
  assert.equal(upload.pathname, "/telclosync/health/incoming/" + batchId + ".txt");
  assert.equal(upload.searchParams.get("X-Amz-Expires"), "300");
  assert.equal(upload.searchParams.get("X-Amz-SignedHeaders"), "content-type;host;x-amz-meta-sha256");
  assert.match(upload.searchParams.get("X-Amz-Signature"), /^[a-f0-9]{64}$/);
  assert.deepEqual(bindings.HEALTH_BUCKET.putCalls, []);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, []);
});

test("Worker refuses raw text fields and accepts only hashes and numeric metadata", async () => {
  const bindings = env();
  const input = await metadata();
  const response = await handleRequest(request("/api/batches/prepare", {
    ...input,
    text: "https://upstream-user:top-secret@provider.example/get.php?username=alice&password=hunter2"
  }), bindings);
  assert.equal(response.status, 400);
  assert.equal((await response.json()).error, "invalid_metadata");
  assert.deepEqual(bindings.HEALTH_BUCKET.putCalls, []);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, []);
});

test("commit writes only the incoming metadata marker after the browser upload", async () => {
  const bindings = env();
  const input = await metadata();
  const batchId = await expectedBatchId(input);
  const response = await handleRequest(request(
    "/api/batches/commit",
    input,
    "POST",
    TOKEN,
    { "x-teclosync-batch-id": batchId }
  ), bindings);
  const result = await response.json();
  assert.equal(response.status, 201);
  assert.equal(result.batchId, batchId);
  assert.deepEqual(bindings.HEALTH_BUCKET.putCalls, [
    "telclosync/health/incoming/" + batchId + ".meta.json"
  ]);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, []);
  const marker = JSON.parse(bindings.HEALTH_BUCKET.objects.get(
    "telclosync/health/incoming/" + batchId + ".meta.json"
  ));
  assert.equal(marker.schema, 1);
  assert.equal(marker.count, input.lineCount);
  assert.equal(marker.sha256, input.sha256);
});

test("commit marker rejects a mismatched batch ID", async () => {
  const bindings = env();
  const input = await metadata();
  const response = await handleRequest(request(
    "/api/batches/commit",
    input,
    "POST",
    TOKEN,
    { "x-teclosync-batch-id": "h0-" + "0".repeat(32) }
  ), bindings);
  assert.equal(response.status, 400);
  assert.equal((await response.json()).error, "batch_id_mismatch");
  assert.deepEqual(bindings.HEALTH_BUCKET.putCalls, []);
});

test("metadata bounds and signing configuration are enforced", async () => {
  const bindings = env();
  const tooMany = await handleRequest(request("/api/batches/prepare", {
    ...(await metadata()), lineCount: 5001
  }), bindings);
  assert.equal(tooMany.status, 400);
  bindings.R2_SECRET_ACCESS_KEY = "";
  const missingSigning = await handleRequest(request("/api/batches/prepare", await metadata()), bindings);
  assert.equal(missingSigning.status, 503);
  assert.equal((await missingSigning.json()).error, "upload_signing_not_configured");
  assert.deepEqual(bindings.HEALTH_BUCKET.putCalls, []);
});

test("latest report exposes only allowlisted counts and fixed report keys", async () => {
  const bindings = env();
  bindings.HEALTH_BUCKET.objects.set("telclosync/health/reports/current.json", JSON.stringify({
    runId: "20261228T010000Z-123", updatedAt: "2026-12-28T01:00:00+00:00"
  }));
  bindings.HEALTH_BUCKET.objects.set("telclosync/health/reports/20261228T010000Z-123.json", JSON.stringify({
    runId: "20261228T010000Z-123", ok: 12, failed: 2, active: 12, dryRun: false,
    reused: 4, inconclusive: 2, rateLimited: 2,
    manifest: { "secret-url": "https://u:p@example.com" },
    batchResults: [{ url: "https://source.example/secret" }]
  }));
  const response = await handleRequest(request("/api/health/latest", undefined, "GET"), bindings);
  const result = await response.json();
  assert.equal(response.status, 200);
  assert.equal(result.summary.ok, 12);
  assert.equal(result.summary.failed, 2);
  assert.equal(result.summary.reused, 4);
  assert.equal(result.summary.inconclusive, 2);
  assert.equal(result.summary.rateLimited, 2);
  assert.equal("manifest" in result, false);
  assert.equal(JSON.stringify(result).includes("secret-url"), false);
  assert.equal(JSON.stringify(result).includes("https://u:p@example.com"), false);
  assert.equal(JSON.stringify(result).includes("source.example"), false);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, [
    "telclosync/health/reports/current.json",
    "telclosync/health/reports/20261228T010000Z-123.json"
  ]);
});

test("per-batch report returns indexed statuses and counts while dropping every unapproved field", async () => {
  const bindings = env();
  const batchId = "h0-" + "1".repeat(32);
  bindings.HEALTH_BUCKET.objects.set("telclosync/health/reports/batches/" + batchId + ".json", JSON.stringify({
    schema: 1,
    batchId,
    runId: "20261228T010000Z-123",
    updatedAt: "2026-12-28T01:00:00+00:00",
    batchStatus: "processed",
    privateManifest: { url: "https://upstream-user:secret@provider.example/list.m3u" },
    items: [
      { index: 1, status: "healthy", reasonCode: null, totalEntries: 45, channels: 40, vod: 5,
        sampledStreams: 10, samplePopulation: 240, samplePassed: 8, sampleFailed: 2,
        sampleInconclusive: 0, sampleRequired: 2, samplePopulationComplete: true, reused: true,
        url: "https://source.example/a", credentials: "secret" },
      { index: 2, status: "failed", reasonCode: "sample_failed", url: "https://source.example/b" },
      { index: 3, status: "duplicate", reasonCode: "duplicate_in_batch" },
      { index: 4, status: "invalid", reasonCode: "no_valid_url" },
      { index: 5, status: "deferred", reasonCode: "rate_limited", inconclusive: true,
        sampledStreams: 10, samplePopulation: 240, samplePassed: 1, sampleFailed: 2,
        sampleInconclusive: 7, sampleRequired: 2, samplePopulationComplete: true },
      { index: 7, status: "deferred", reasonCode: "time_budget" },
      { index: 6, status: "admin", reasonCode: "bad", secret: "drop" }
    ]
  }));
  const response = await handleRequest(request("/api/health/batches/" + batchId, undefined, "GET"), bindings);
  const result = await response.json();
  assert.equal(response.status, 200);
  assert.equal(result.batchId, batchId);
  assert.deepEqual(result.items.map((item) => [item.index, item.status]), [
    [1, "healthy"], [2, "failed"], [3, "duplicate"], [4, "invalid"],
    [5, "deferred"], [7, "deferred"]
  ]);
  assert.deepEqual(
    [result.items[0].totalEntries, result.items[0].channels, result.items[0].vod],
    [45, 40, 5]
  );
  assert.deepEqual(
    [result.items[0].sampledStreams, result.items[0].samplePopulation, result.items[0].samplePassed],
    [10, 240, 8]
  );
  assert.equal(result.items[0].samplePopulationComplete, true);
  assert.equal(result.items[0].reused, true);
  assert.equal(result.items[4].reasonCode, "rate_limited");
  assert.equal(result.items[4].inconclusive, true);
  assert.deepEqual(
    [result.items[4].sampledStreams, result.items[4].sampleInconclusive],
    [10, 7]
  );
  assert.equal("totalEntries" in result.items[1], false);
  assert.doesNotMatch(JSON.stringify(result), /provider\\.example|source\\.example|upstream-user|credentials|secret/);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, [
    "telclosync/health/reports/batches/" + batchId + ".json"
  ]);
});

test("invalid batch report IDs and absent reports never trigger object listing or arbitrary reads", async () => {
  const bindings = env();
  const invalid = await handleRequest(request("/api/health/batches/not-a-generated-id", undefined, "GET"), bindings);
  assert.equal(invalid.status, 400);
  const missing = await handleRequest(request("/api/health/batches/h0-" + "2".repeat(32), undefined, "GET"), bindings);
  assert.equal(missing.status, 200);
  assert.equal((await missing.json()).available, false);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, [
    "telclosync/health/reports/batches/h0-" + "2".repeat(32) + ".json"
  ]);
});

test("Worker never reads incoming objects and has no catalogue, manifest or live-state endpoint", async () => {
  const bindings = env();
  for (const path of [
    "/api/catalogue",
    "/api/health/manifest",
    "/api/health/incoming",
    "/api/state/current",
    "/api/state/manifest",
    "/api/batches"
  ]) {
    const response = await handleRequest(request(path, undefined, "GET"), bindings);
    assert.equal(response.status, 404, path);
  }
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, []);
  assert.deepEqual(bindings.HEALTH_BUCKET.putCalls, []);
});

test("unsupported methods are not exposed", async () => {
  const bindings = env();
  const method = await handleRequest(request("/api/batches/prepare", undefined, "GET"), bindings);
  assert.equal(method.status, 404);
});

test("health prefix cannot overlap production state", async () => {
  const bindings = env();
  bindings.HEALTH_PREFIX = "telclosync/state";
  const response = await handleRequest(request("/api/health/latest", undefined, "GET"), bindings);
  assert.equal(response.status, 500);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, []);
});

test("missing report is an authenticated empty state, not an auth failure", async () => {
  const bindings = env();
  const response = await handleRequest(request("/api/health/latest", undefined, "GET"), bindings);
  assert.equal(response.status, 200);
  assert.equal((await response.json()).available, false);
});

test("chunked intake capabilities expose the adaptive safety envelope", async () => {
  const response = await handleRequest(request("/api/intake/capabilities", undefined, "GET"), env());
  const result = await response.json();
  assert.equal(response.status, 200);
  assert.deepEqual(result.limits, {
    maxChunkBytes: 1_750_000,
    maxChunkLines: 4_500,
    maxChunkItems: 9_000,
    maxSubmissionBytes: 32 * 1024 * 1024,
    maxChunks: 18,
    previewItems: 200
  });
});

test("chunked prepare validates per-chunk limits and source-index metadata", async () => {
  const bindings = env();
  const input = {
    ...(await metadata()),
    submissionKey: "client-key-1234567890-c1",
    submissionGroup: "client-group-1234567890",
    chunkIndex: 1,
    chunkCount: 2,
    sourceIndexStart: 101,
    indexedItems: 2
  };
  const good = await handleRequest(request("/api/batches/prepare", input), bindings);
  assert.equal(good.status, 200);
  const tooLarge = await handleRequest(request("/api/batches/prepare", {
    ...input, payloadBytes: 1_750_001
  }), bindings);
  assert.equal(tooLarge.status, 400);
  assert.equal((await tooLarge.json()).error, "intake_chunk_limit_exceeded");
  const invalidRange = await handleRequest(request("/api/batches/prepare", {
    ...input, chunkIndex: 3
  }), bindings);
  assert.equal(invalidRange.status, 400);
});

test("chunk commit marker persists the original submission index range", async () => {
  const bindings = env();
  const input = {
    ...(await metadata()),
    submissionKey: "client-key-1234567890-c2",
    submissionGroup: "client-group-1234567890",
    chunkIndex: 2,
    chunkCount: 2,
    sourceIndexStart: 9001,
    indexedItems: 4
  };
  const batchId = await expectedBatchId(input);
  const response = await handleRequest(request(
    "/api/batches/commit", input, "POST", TOKEN,
    { "x-teclosync-batch-id": batchId }
  ), bindings);
  assert.equal(response.status, 201);
  const marker = JSON.parse(bindings.HEALTH_BUCKET.objects.get(
    "telclosync/health/incoming/" + batchId + ".meta.json"
  ));
  assert.equal(marker.submissionGroup, input.submissionGroup);
  assert.equal(marker.chunkIndex, 2);
  assert.equal(marker.chunkCount, 2);
  assert.equal(marker.sourceIndexStart, 9001);
  assert.equal(marker.indexedItems, 4);
  assert.equal(marker.payloadBytes, input.payloadBytes);
});
