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
const env = () => ({
  INTAKE_TOKEN: TOKEN, HEALTH_PREFIX: "telclosync/health", PRODUCTION_PREFIX: "telclosync/state",
  HEALTH_BUCKET: new MemoryBucket(), ASSETS: { fetch: async () => new Response("app") }
});
function post(body, token = TOKEN) {
  return new Request("https://intake.example/api/batches", {
    method: "POST", headers: { authorization: "Bearer " + token, "content-type": "application/json" },
    body: JSON.stringify(body)
  });
}

test("unauthenticated requests are rejected before storage", async () => {
  const bindings = env();
  const response = await handleRequest(post({ submissionKey: "1234567890123456", text: "https://x.example/a" }, "wrong"), bindings);
  assert.equal(response.status, 401);
  assert.equal(bindings.HEALTH_BUCKET.putCalls.length, 0);
});

test("submission writes text first and metadata last with deterministic id", async () => {
  const bindings = env();
  const body = { submissionKey: "client-key-1234567890", text: "https://x.example/list.m3u\nhttps://y.example/get.php?username=u&password=p\n" };
  const first = await handleRequest(post(body), bindings);
  const firstData = await first.json();
  assert.equal(first.status, 201);
  assert.match(firstData.batchId, /^h0-[a-f0-9]{32}$/);
  assert.deepEqual(bindings.HEALTH_BUCKET.putCalls, [
    "telclosync/health/incoming/" + firstData.batchId + ".txt",
    "telclosync/health/incoming/" + firstData.batchId + ".meta.json"
  ]);
  const metadata = JSON.parse(bindings.HEALTH_BUCKET.objects.get("telclosync/health/incoming/" + firstData.batchId + ".meta.json"));
  assert.equal(metadata.schema, 1);
  assert.equal(metadata.count, 2);
  assert.equal(metadata.sha256, firstData.sha256);
  bindings.HEALTH_BUCKET.putCalls.length = 0;
  const second = await handleRequest(post(body), bindings);
  assert.equal((await second.json()).batchId, firstData.batchId);
  assert.deepEqual(bindings.HEALTH_BUCKET.putCalls, [
    "telclosync/health/incoming/" + firstData.batchId + ".txt",
    "telclosync/health/incoming/" + firstData.batchId + ".meta.json"
  ]);
});

test("M3U channel bodies are rejected and never written", async () => {
  const bindings = env();
  const response = await handleRequest(post({
    submissionKey: "client-key-1234567890",
    text: "#EXTM3U\n#EXTINF:-1,Channel\nhttps://stream.example/1.ts\n"
  }), bindings);
  assert.equal(response.status, 400);
  assert.equal((await response.json()).error, "playlist_body");
  assert.equal(bindings.HEALTH_BUCKET.putCalls.length, 0);
});

test("line and byte limits are enforced", async () => {
  const bindings = env();
  const tooMany = Array.from({ length: 5001 }, (_, i) => "https://x.example/" + i).join("\n");
  const response = await handleRequest(post({ submissionKey: "client-key-1234567890", text: tooMany }), bindings);
  assert.equal(response.status, 400);
  assert.equal((await response.json()).error, "too_many_lines");
  const huge = await handleRequest(post({ submissionKey: "client-key-1234567890", text: "x".repeat(2_000_001) }), bindings);
  assert.equal(huge.status, 413);
  assert.equal(bindings.HEALTH_BUCKET.putCalls.length, 0);
});

test("latest report exposes only allowlisted counts and fixed report keys", async () => {
  const bindings = env();
  bindings.HEALTH_BUCKET.objects.set("telclosync/health/reports/current.json", JSON.stringify({
    runId: "20261228T010000Z-123", updatedAt: "2026-12-28T01:00:00+00:00"
  }));
  bindings.HEALTH_BUCKET.objects.set("telclosync/health/reports/20261228T010000Z-123.json", JSON.stringify({
    runId: "20261228T010000Z-123", ok: 12, failed: 2, active: 12, dryRun: false,
    manifest: { "secret-url": "https://u:p@example.com" }
  }));
  const request = new Request("https://intake.example/api/health/latest", {
    headers: { authorization: "Bearer " + TOKEN }
  });
  const response = await handleRequest(request, bindings);
  const result = await response.json();
  assert.equal(response.status, 200);
  assert.equal(result.summary.ok, 12);
  assert.equal(result.summary.failed, 2);
  assert.equal("manifest" in result, false);
  assert.equal(JSON.stringify(result).includes("secret-url"), false);
  assert.equal(JSON.stringify(result).includes("https://u:p@example.com"), false);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, [
    "telclosync/health/reports/current.json",
    "telclosync/health/reports/20261228T010000Z-123.json"
  ]);
});

test("worker never reads incoming objects and has no catalogue, manifest or live-state endpoint", async () => {
  const bindings = env();
  const upstream = "https://upstream-user:top-secret@provider.example/get.php?username=alice&password=hunter2";
  const accepted = await handleRequest(post({
    submissionKey: "client-key-1234567890",
    text: upstream
  }), bindings);
  const receipt = await accepted.text();
  assert.equal(accepted.status, 201);
  assert.doesNotMatch(receipt, /upstream-user|top-secret|provider\.example|alice|hunter2|get\.php/);
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, []);
  assert.ok(bindings.HEALTH_BUCKET.putCalls.every((key) => key.startsWith("telclosync/health/incoming/")));

  for (const path of [
    "/api/catalogue",
    "/api/health/manifest",
    "/api/health/incoming",
    "/api/state/current",
    "/api/state/manifest"
  ]) {
    const response = await handleRequest(new Request("https://intake.example" + path), bindings);
    assert.equal(response.status, 404, path);
  }
  assert.deepEqual(bindings.HEALTH_BUCKET.getCalls, []);
});

test("arbitrary API paths and unsupported methods are not exposed", async () => {
  const bindings = env();
  const response = await handleRequest(new Request("https://intake.example/api/state/manifest"), bindings);
  assert.equal(response.status, 404);
  const method = await handleRequest(new Request("https://intake.example/api/batches", { method: "GET" }), bindings);
  assert.equal(method.status, 404);
});

test("health prefix cannot overlap production state", async () => {
  const bindings = env();
  bindings.HEALTH_PREFIX = "telclosync/state";
  const response = await handleRequest(post({ submissionKey: "client-key-1234567890", text: "https://x.example/a" }), bindings);
  assert.equal(response.status, 500);
  assert.equal(bindings.HEALTH_BUCKET.putCalls.length, 0);
});

test("missing report is an authenticated empty state, not an auth failure", async () => {
  const bindings = env();
  const request = new Request("https://intake.example/api/health/latest", {
    headers: { authorization: "Bearer " + TOKEN }
  });
  const response = await handleRequest(request, bindings);
  assert.equal(response.status, 200);
  assert.equal((await response.json()).available, false);
});
