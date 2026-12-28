import test from "node:test";
import assert from "node:assert/strict";
import {
  PUBLIC_CATALOGUE_INDEX_URL,
  publishedCatalogueModel,
  renderPublishedPlaylists
} from "../public/catalogue.js";

class FakeElement {
  constructor(tagName) {
    this.tagName = tagName;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.className = "";
    this._text = "";
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(""); }
}
const fakeDocument = { createElement: (tag) => new FakeElement(tag) };

function serialize(node) {
  return JSON.stringify({
    tagName: node.tagName,
    text: node._text,
    className: node.className,
    href: node.href,
    target: node.target,
    rel: node.rel,
    dataset: node.dataset,
    attributes: node.attributes,
    children: node.children.map(serialize)
  });
}

test("published output links come only from the public index and rendered output never includes upstream URLs or credentials", () => {
  const upstream = "https://upstream-user:top-secret@provider.example/get.php?username=alice&password=hunter2";
  const catalogue = {
    schemaVersion: 1,
    provider: "Teclosync",
    releaseId: "20261228T010000Z",
    generatedAt: "2026-12-28T01:00:00+00:00",
    playlistCount: 1,
    channelCount: 42,
    privateHealthManifest: { sourceUrl: upstream, credential: "top-secret" },
    playlists: [{
      id: "sweden-live",
      name: "Sweden Live",
      category: "live_tv",
      region: "se",
      channelCount: 42,
      status: "ok",
      dataState: "fresh",
      path: "releases/20261228T010000Z/playlists/sweden-live.m3u8",
      upstreamUrl: upstream,
      username: "alice",
      password: "hunter2"
    }]
  };
  const container = new FakeElement("section");
  const model = renderPublishedPlaylists(container, catalogue, fakeDocument);
  const output = serialize(container);
  const expected = new URL(
    "releases/20261228T010000Z/playlists/sweden-live.m3u8",
    PUBLIC_CATALOGUE_INDEX_URL
  ).href;

  assert.equal(model.playlistCount, 1);
  assert.equal(model.playlists[0].url, expected);
  assert.match(output, /Sweden Live/);
  assert.match(output, /Copy/);
  assert.match(output, new RegExp(expected.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.doesNotMatch(output, /upstream-user|top-secret|hunter2|alice|provider\.example|get\.php|privateHealthManifest/i);
});

test("published catalogue ignores paths that do not exactly match the index release and playlist id", () => {
  const model = publishedCatalogueModel({
    schemaVersion: 1,
    releaseId: "release-1",
    playlists: [
      { id: "valid-source", name: "Valid", channelCount: 2, path: "releases/release-1/playlists/valid-source.m3u8" },
      { id: "bad-source", name: "Injected", channelCount: 1, path: "https://evil.example/playlist.m3u8" },
      { id: "../escape", name: "Traversal", channelCount: 1, path: "releases/release-1/playlists/../escape.m3u8" }
    ]
  });
  assert.equal(model.playlistCount, 1);
  assert.equal(model.playlists[0].id, "valid-source");
});

test("invalid or absent public catalogue renders a safe empty state", () => {
  const container = new FakeElement("section");
  const model = renderPublishedPlaylists(container, null, fakeDocument);
  assert.equal(model, null);
  assert.match(container.textContent, /No published playlist outputs/);
});
