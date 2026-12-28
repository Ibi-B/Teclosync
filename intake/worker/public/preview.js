const MAX_INDEXED_ITEMS = 10_000;

function cleanLine(value) {
  return value.replace(/^[ \t\r\n\uFEFF]+|[ \t\r\n\uFEFF]+$/g, "");
}

function extractUrls(line) {
  const matches = line.match(/https?:\/\/[^\s<>"'\[\]()]+/gi) || [];
  const unique = new Set();
  for (const raw of matches) {
    const value = raw.replace(/[.,;:!?]+$/g, "");
    try {
      const parsed = new URL(value);
      if (["http:", "https:"].includes(parsed.protocol) && parsed.hostname) unique.add(value);
    } catch { /* Invalid candidates are represented by a safe invalid row. */ }
  }
  return [...unique];
}

function normalizedUrlKey(value) {
  const parsed = new URL(value);
  const auth = parsed.username
    ? parsed.username + (parsed.password ? ":" + parsed.password : "") + "@"
    : "";
  const query = [...parsed.searchParams.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]) || a[1].localeCompare(b[1]));
  const search = new URLSearchParams(query).toString();
  return parsed.protocol.toLowerCase() + "//" + auth + parsed.host.toLowerCase() +
    parsed.pathname + (search ? "?" + search : "");
}

/**
 * Produces a display-safe, index-stable preview. Raw source URLs are never
 * returned, allowing callers to render statuses without rendering credentials.
 *
 * Each extracted URL gets a number. Each invalid meaningful line also consumes
 * one number. Duplicates consume their own number and never renumber later rows.
 */
export function buildSubmissionPreview(text) {
  const rawBytes = new TextEncoder().encode(text).byteLength;
  const lines = text.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/).map(cleanLine);
  const meaningful = lines.filter((line) => line && !line.startsWith("#"));
  const playlistBody = lines.some((line) => line.toUpperCase().startsWith("#EXT"));
  const seen = new Set();
  const entries = [];
  let sourceIndex = 0;
  let urls = 0;
  let unique = 0;
  let duplicates = 0;
  let badLines = 0;
  let tooManyEntries = false;

  for (const line of meaningful) {
    const found = extractUrls(line);
    if (!found.length) {
      sourceIndex++;
      if (sourceIndex > MAX_INDEXED_ITEMS) {
        tooManyEntries = true;
        break;
      }
      badLines++;
      entries.push({ index: sourceIndex, status: "invalid", reasonCode: "no_valid_url" });
      continue;
    }

    for (const value of found) {
      sourceIndex++;
      if (sourceIndex > MAX_INDEXED_ITEMS) {
        tooManyEntries = true;
        break;
      }
      urls++;
      let key;
      try { key = normalizedUrlKey(value); } catch { key = value; }
      if (seen.has(key)) {
        duplicates++;
        entries.push({ index: sourceIndex, status: "duplicate", reasonCode: "duplicate_in_batch" });
      } else {
        seen.add(key);
        unique++;
        entries.push({ index: sourceIndex, status: "ready", reasonCode: null });
      }
    }
    if (tooManyEntries) break;
  }

  return {
    lines: meaningful.length,
    urls,
    unique,
    duplicates,
    badLines,
    bytes: rawBytes,
    playlistBody,
    tooManyEntries,
    valid: !playlistBody && !tooManyEntries && meaningful.length > 0 && meaningful.length <= 5000 && rawBytes <= 2_000_000,
    entries
  };
}
