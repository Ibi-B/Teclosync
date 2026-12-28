export const PUBLIC_CATALOGUE_INDEX_URL = "https://raw.githubusercontent.com/Ibi-B/Teclosync/teclosync-public/iptv/catalogue.json";

const RELEASE_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const SOURCE_ID = /^[a-z0-9][a-z0-9-]{0,63}$/;

function safeLabel(value, fallback = "") {
  if (typeof value !== "string") return fallback;
  const cleaned = value
    .replace(/https?:\/\/[^\s<>"']+/gi, "")
    .replace(/\b(?:username|user|password|passwd|token|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*[^\s,;]+/gi, "")
    .replace(/[\u0000-\u001f\u007f]/g, " ")
    .trim()
    .slice(0, 100);
  return cleaned || fallback;
}

function safeCount(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : 0;
}

/**
 * Accept only schema-v1 rows whose relative path exactly matches the
 * publisher's release/id contract. Unknown fields (including any upstream
 * URLs or private manifest data) are deliberately discarded.
 */
export function publishedCatalogueModel(catalogue) {
  if (!catalogue || typeof catalogue !== "object" || catalogue.schemaVersion !== 1) return null;
  const releaseId = typeof catalogue.releaseId === "string" ? catalogue.releaseId : "";
  if (!RELEASE_ID.test(releaseId)) return null;

  const playlists = [];
  if (Array.isArray(catalogue.playlists)) {
    for (const entry of catalogue.playlists) {
      if (!entry || typeof entry !== "object") continue;
      const id = typeof entry.id === "string" ? entry.id : "";
      if (!SOURCE_ID.test(id)) continue;
      const expectedPath = `releases/${releaseId}/playlists/${id}.m3u8`;
      if (entry.path !== expectedPath) continue;

      playlists.push({
        id,
        name: safeLabel(entry.name, id),
        category: safeLabel(entry.category, "other"),
        region: safeLabel(entry.region),
        channelCount: safeCount(entry.channelCount),
        status: safeLabel(entry.status, "unknown"),
        dataState: safeLabel(entry.dataState, "unknown"),
        path: expectedPath,
        url: new URL(expectedPath, PUBLIC_CATALOGUE_INDEX_URL).href
      });
    }
  }

  return {
    releaseId,
    generatedAt: safeLabel(catalogue.generatedAt, "unknown"),
    playlistCount: playlists.length,
    channelCount: playlists.reduce((total, item) => total + item.channelCount, 0),
    playlists
  };
}

export function renderPublishedPlaylists(container, catalogue, documentRef = document) {
  const model = publishedCatalogueModel(catalogue);
  container.replaceChildren();

  if (!model || model.playlists.length === 0) {
    const empty = documentRef.createElement("p");
    empty.className = "empty-state";
    empty.textContent = "No published playlist outputs are available in the public catalogue index.";
    container.append(empty);
    return model;
  }

  for (const item of model.playlists) {
    const row = documentRef.createElement("article");
    row.className = "published-row";

    const details = documentRef.createElement("div");
    details.className = "published-details";
    const title = documentRef.createElement("h3");
    title.textContent = item.name;
    const metadata = documentRef.createElement("p");
    metadata.textContent = [item.category, item.region, item.channelCount.toLocaleString() + " channels", item.status, item.dataState]
      .filter(Boolean).join(" · ");
    details.append(title, metadata);

    const actions = documentRef.createElement("div");
    actions.className = "published-actions";
    const link = documentRef.createElement("a");
    link.href = item.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = item.url;
    link.className = "published-url";

    const copy = documentRef.createElement("button");
    copy.type = "button";
    copy.className = "button button-secondary copy-button";
    copy.dataset.copyUrl = item.url;
    copy.textContent = "Copy";
    copy.setAttribute("aria-label", "Copy " + item.name + " published playlist URL");

    actions.append(link, copy);
    row.append(details, actions);
    container.append(row);
  }

  return model;
}
