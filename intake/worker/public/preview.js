const DEFAULT_LIMITS = Object.freeze({
  maxChunkBytes: 1_750_000,
  maxChunkLines: 4_500,
  maxChunkItems: 9_000,
  maxSubmissionBytes: 32 * 1024 * 1024,
  maxChunks: 18,
  previewItems: 200
});

function resolveLimits(value = {}) {
  const positive = (key, fallback) =>
    Number.isSafeInteger(value[key]) && value[key] > 0 ? value[key] : fallback;
  return {
    maxChunkBytes: positive("maxChunkBytes", DEFAULT_LIMITS.maxChunkBytes),
    maxChunkLines: positive("maxChunkLines", DEFAULT_LIMITS.maxChunkLines),
    maxChunkItems: positive("maxChunkItems", DEFAULT_LIMITS.maxChunkItems),
    maxSubmissionBytes: positive("maxSubmissionBytes", DEFAULT_LIMITS.maxSubmissionBytes),
    maxChunks: positive("maxChunks", DEFAULT_LIMITS.maxChunks),
    previewItems: positive("previewItems", DEFAULT_LIMITS.previewItems)
  };
}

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
 * Builds a bounded, privacy-safe preview and an adaptive chunk plan.
 * The preview contains no submitted URL or raw payload text.
 */
function scanSubmission(text, suppliedLimits = {}, includePayload = false) {
  const limits = resolveLimits(suppliedLimits);
  const encoder = new TextEncoder();
  const rawBytes = encoder.encode(text).byteLength;
  if (rawBytes > limits.maxSubmissionBytes) {
    return {
      lines: 0, urls: 0, unique: 0, duplicates: 0, badLines: 0,
      bytes: rawBytes, playlistBody: false, tooManyEntries: false,
      tooManyChunks: false, oversizedLine: false, entries: [],
      entriesTruncated: false, indexedItems: 0, chunks: [], chunkCount: 0,
      valid: false, limits
    };
  }

  const seen = new Set();
  const entries = [];
  const chunks = [];
  let current = null;
  let sourceIndex = 0;
  let lines = 0;
  let urls = 0;
  let unique = 0;
  let duplicates = 0;
  let badLines = 0;
  let playlistBody = false;
  let oversizedLine = false;

  const startChunk = () => ({
    sourceIndexStart: sourceIndex + 1,
    lineCount: 0,
    indexedItems: 0,
    payloadBytes: 0,
    lines: includePayload ? [] : null
  });
  const flushChunk = () => {
    if (!current || current.lineCount === 0) return;
    const chunkIndex = chunks.length + 1;
    const chunk = {
      chunkIndex,
      sourceIndexStart: current.sourceIndexStart,
      lineCount: current.lineCount,
      indexedItems: current.indexedItems,
      payloadBytes: current.payloadBytes
    };
    if (includePayload) chunk.payload = current.lines.join("\n") + "\n";
    chunks.push(chunk);
    current = null;
  };
  const addPreviewEntry = (index, status, reasonCode) => {
    if (entries.length < limits.previewItems) {
      entries.push({ index, status, reasonCode });
    }
  };

  const physicalLines = text.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/);
  for (const raw of physicalLines) {
    const line = cleanLine(raw);
    if (!line) continue;
    if (line.startsWith("#")) {
      if (line.toUpperCase().startsWith("#EXT")) playlistBody = true;
      continue;
    }

    lines++;
    const found = extractUrls(line);
    const itemCount = found.length || 1;
    const lineBytes = encoder.encode(line + "\n").byteLength;
    if (lineBytes > limits.maxChunkBytes || itemCount > limits.maxChunkItems) {
      oversizedLine = true;
      sourceIndex += itemCount;
      continue;
    }

    if (current && (
      current.lineCount + 1 > limits.maxChunkLines ||
      current.indexedItems + itemCount > limits.maxChunkItems ||
      current.payloadBytes + lineBytes > limits.maxChunkBytes
    )) {
      flushChunk();
    }
    if (!current) current = startChunk();
    current.lineCount++;
    current.indexedItems += itemCount;
    current.payloadBytes += lineBytes;
    if (includePayload) current.lines.push(line);

    if (!found.length) {
      sourceIndex++;
      badLines++;
      addPreviewEntry(sourceIndex, "invalid", "no_valid_url");
      continue;
    }

    for (const value of found) {
      sourceIndex++;
      urls++;
      let key;
      try { key = normalizedUrlKey(value); } catch { key = value; }
      if (seen.has(key)) {
        duplicates++;
        addPreviewEntry(sourceIndex, "duplicate", "duplicate_in_batch");
      } else {
        seen.add(key);
        unique++;
        addPreviewEntry(sourceIndex, "ready", null);
      }
    }
  }
  flushChunk();

  const tooManyChunks = chunks.length > limits.maxChunks;
  const totalChunkBytes = chunks.reduce((sum, chunk) => sum + chunk.payloadBytes, 0);
  const valid = lines > 0 && !playlistBody && !oversizedLine &&
    !tooManyChunks && chunks.length > 0 && rawBytes <= limits.maxSubmissionBytes;
  return {
    lines,
    urls,
    unique,
    duplicates,
    badLines,
    bytes: rawBytes,
    chunkBytes: totalChunkBytes,
    indexedItems: sourceIndex,
    playlistBody,
    tooManyEntries: false,
    tooManyChunks,
    oversizedLine,
    entries,
    entriesTruncated: sourceIndex > entries.length,
    chunks,
    chunkCount: chunks.length,
    estimatedIntakeObjects: chunks.length * 2,
    valid,
    limits
  };
}

export function buildSubmissionPreview(text, limits = {}) {
  return scanSubmission(text, limits, false);
}

/** Returns bounded raw chunks for upload; callers must not render or log them. */
export function splitSubmissionIntoChunks(text, limits = {}) {
  const result = scanSubmission(text, limits, true);
  if (!result.valid) throw new Error("submission_does_not_fit_intake_budget");
  return result.chunks;
}
