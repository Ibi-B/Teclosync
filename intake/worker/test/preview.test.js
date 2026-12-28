import test from "node:test";
import assert from "node:assert/strict";
import { buildSubmissionPreview } from "../public/preview.js";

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

test("preview rejects batches whose indexed report would exceed the Worker limit", () => {
  const line = Array.from({ length: 10_001 }, (_, index) => "https://x.example/" + index).join(" ");
  const preview = buildSubmissionPreview(line);
  assert.equal(preview.tooManyEntries, true);
  assert.equal(preview.entries.length, 10_000);
  assert.equal(preview.valid, false);
});
