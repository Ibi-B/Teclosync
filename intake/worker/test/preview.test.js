import test from "node:test";
import assert from "node:assert/strict";
import { buildSubmissionPreview, splitSubmissionIntoChunks } from "../public/preview.js";

const secret = "https://upstream-user:top-secret@provider.example/get.php?username=alice&password=hunter2";

test("source indexes remain stable across duplicates and invalid lines", () => {
  const preview = buildSubmissionPreview([
    "https://provider.example/a.m3u",
    "https://provider.example/a.m3u",
    "not-a-url",
    "https://provider.example/b.m3u"
  ].join("\n"));

  assert.deepEqual(preview.entries, [
    { index: 1, status: "ready", reasonCode: null },
    { index: 2, status: "duplicate", reasonCode: "duplicate_in_batch" },
    { index: 3, status: "invalid", reasonCode: "no_valid_url" },
    { index: 4, status: "ready", reasonCode: null }
  ]);
  assert.equal(preview.unique, 2);
  assert.equal(preview.duplicates, 1);
  assert.equal(preview.badLines, 1);
});

test("normalized equivalent URLs are marked duplicate but retain their own index", () => {
  const preview = buildSubmissionPreview([
    "HTTP://Example.test:80/list.m3u?password=p&username=u#first",
    "http://example.test/list.m3u?username=u&password=p#second"
  ].join("\n"));
  assert.deepEqual(preview.entries.map((entry) => [entry.index, entry.status]), [
    [1, "ready"], [2, "duplicate"]
  ]);
});

test("multiple URLs in a line receive consecutive indexes and within-line duplicates are collapsed", () => {
  const preview = buildSubmissionPreview([
    "https://one.example/list.m3u https://two.example/list.m3u https://one.example/list.m3u",
    "invalid"
  ].join("\n"));
  assert.deepEqual(preview.entries.map((entry) => [entry.index, entry.status]), [
    [1, "ready"], [2, "ready"], [3, "invalid"]
  ]);
});

test("preview output contains no raw source URLs or credentials", () => {
  const preview = buildSubmissionPreview(secret + "\nnot-a-url");
  const renderedModel = JSON.stringify(preview);
  assert.doesNotMatch(renderedModel, /upstream-user|top-secret|provider\.example|alice|hunter2|get\.php/);
  assert.deepEqual(preview.entries.map((entry) => entry.index), [1, 2]);
});

test("M3U bodies remain invalid before submission", () => {
  const preview = buildSubmissionPreview("#EXTM3U\n#EXTINF:-1,Channel\nhttps://stream.example/1.ts");
  assert.equal(preview.playlistBody, true);
  assert.equal(preview.valid, false);
});

test("preview marks a single overfull line for manual splitting without retaining its URLs", () => {
  const line = Array.from({ length: 9_001 }, (_, index) => "https://x.example/" + index).join(" ");
  const preview = buildSubmissionPreview(line);
  assert.equal(preview.oversizedLine, true);
  assert.equal(preview.valid, false);
  assert.equal(preview.entries.length, 0);
  assert.doesNotMatch(JSON.stringify(preview), /x\\.example/);
});

test("large submissions are split into bounded chunks with continuous source indexes", () => {
  const limits = {
    maxChunkBytes: 120,
    maxChunkLines: 2,
    maxChunkItems: 3,
    maxSubmissionBytes: 4096,
    maxChunks: 10,
    previewItems: 20
  };
  const input = [
    "https://one.example/list.m3u",
    "https://two.example/list.m3u",
    "invalid-row",
    "https://three.example/list.m3u"
  ].join("\n");
  const preview = buildSubmissionPreview(input, limits);
  const chunks = splitSubmissionIntoChunks(input, limits);
  assert.equal(preview.valid, true);
  assert.equal(preview.chunkCount, 2);
  assert.deepEqual(preview.chunks.map((chunk) => chunk.sourceIndexStart), [1, 3]);
  assert.deepEqual(chunks.map((chunk) => chunk.indexedItems), [2, 2]);
  assert.deepEqual(chunks.map((chunk) => chunk.chunkIndex), [1, 2]);
  assert.equal(chunks[0].payload, "https://one.example/list.m3u\nhttps://two.example/list.m3u\n");
  assert.equal(chunks[1].payload, "invalid-row\nhttps://three.example/list.m3u\n");
});

test("per-submission safety budget is visible and does not silently truncate", () => {
  const preview = buildSubmissionPreview("12345678901", {
    maxSubmissionBytes: 10
  });
  assert.equal(preview.valid, false);
  assert.equal(preview.bytes, 11);
  assert.equal(preview.chunks.length, 0);
});

test("oversized individual line is rejected instead of split mid-URL", () => {
  const preview = buildSubmissionPreview("https://x.example/" + "a".repeat(200), {
    maxChunkBytes: 50,
    maxSubmissionBytes: 1000
  });
  assert.equal(preview.oversizedLine, true);
  assert.equal(preview.valid, false);
});
