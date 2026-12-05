/* The `titles_csv` option (prd/95 § Decisions).
 *
 * Titles are the one thing the store does not hold: they live in the operator's
 * browser cache and reach this plugin as a file the operator exported from the
 * Titles panel. The file is **read-only input**: never written, never fetched,
 * never sent to megaspeed. A missing or malformed file leaves the tool answers
 * key-shaped and says so in `gaps` — it never invents a title.
 *
 * Contract (pinned by app/test/titles-csv.test.mjs on the exporter side):
 * header `key,summary,issuetype`, RFC 4180 quoting, UTF-8, `\n` line endings.
 */

/** A Jira-shaped key, after the exporter's `STORY:` / `TICKET:` prefix strip. */
const TITLE_KEY = /^[A-Z][A-Z0-9]*-\d+$/;

/** prd/96 §8.3: every attached title is capped, and a cut sets `title_truncated`. */
export const TITLE_CAP = 120;

/** `megaspeed-titles-<tenant>-<YYYYMMDD>.csv`, the exporter's pinned filename. */
const TITLE_FILENAME = /^megaspeed-titles-(.+)-(\d{8})\.csv$/i;

/**
 * The tenant a titles file names, or `null` when the filename is not the
 * exporter's shape. Tenant names may carry hyphens (`demo-tlla`), hence the
 * greedy group; the date is the anchor.
 */
export function parseTitlesFilename(filePath) {
  const name = String(filePath === undefined || filePath === null ? '' : filePath)
    .split(/[\\/]/).pop();
  const match = TITLE_FILENAME.exec(name);
  return match ? { tenant: match[1], date: match[2] } : null;
}

/** `STORY:demo-1` → `DEMO-1`; anything unshaped → `''`. */
export function normalizeTitleKey(value) {
  const key = String(value === undefined || value === null ? '' : value)
    .trim()
    .toUpperCase()
    .replace(/^(STORY|TICKET):/, '');
  return TITLE_KEY.test(key) ? key : '';
}

/**
 * RFC 4180 records: commas split, a quoted field may hold commas, doubled
 * quotes, CR and LF. Hand-written because the file is a contract and a
 * dependency for ~40 lines would be the tail wagging the dog.
 */
export function parseCsv(text) {
  const source = String(text === undefined || text === null ? '' : text).replace(/^\uFEFF/, '');
  const records = [];
  let record = [];
  let field = '';
  let quoted = false;
  let index = 0;
  while (index < source.length) {
    const char = source[index];
    if (quoted) {
      if (char === '"') {
        if (source[index + 1] === '"') {
          field += '"';
          index += 2;
          continue;
        }
        quoted = false;
        index += 1;
        continue;
      }
      field += char;
      index += 1;
      continue;
    }
    if (char === '"') {
      quoted = true;
      index += 1;
      continue;
    }
    if (char === ',') {
      record.push(field);
      field = '';
      index += 1;
      continue;
    }
    if (char === '\r' || char === '\n') {
      if (char === '\r' && source[index + 1] === '\n') index += 1;
      record.push(field);
      field = '';
      records.push(record);
      record = [];
      index += 1;
      continue;
    }
    field += char;
    index += 1;
  }
  if (field !== '' || record.length) {
    record.push(field);
    records.push(record);
  }
  return records;
}

/**
 * `{map, rows, skipped, duplicates, error}` — `rows` counts records that became
 * a title. A row whose key is not key-shaped is skipped and counted; a file
 * without the `key`/`summary` columns is an error with an empty map, never a
 * half-populated one.
 */
export function parseTitlesCsv(text) {
  const records = parseCsv(text);
  if (!records.length) {
    return { map: new Map(), rows: 0, skipped: 0, duplicates: 0, error: 'empty file' };
  }
  const header = records[0].map((cell) => String(cell).trim().toLowerCase());
  const keyAt = header.indexOf('key');
  const summaryAt = header.indexOf('summary');
  const typeAt = header.indexOf('issuetype');
  if (keyAt < 0 || summaryAt < 0) {
    return {
      map: new Map(), rows: 0, skipped: 0, duplicates: 0,
      error: 'header must be key,summary,issuetype',
    };
  }
  const map = new Map();
  let skipped = 0;
  let duplicates = 0;
  for (const record of records.slice(1)) {
    // a blank line is not a malformed row
    if (record.length === 1 && String(record[0]).trim() === '') continue;
    const key = normalizeTitleKey(record[keyAt]);
    if (!key) {
      skipped += 1;
      continue;
    }
    const summary = String(record[summaryAt] === undefined ? '' : record[summaryAt]);
    if (!summary.trim()) {
      skipped += 1;
      continue;
    }
    if (map.has(key)) duplicates += 1;
    map.set(key, {
      summary,
      issuetype: typeAt >= 0 ? String(record[typeAt] === undefined ? '' : record[typeAt]).trim() : '',
    });
  }
  return { map, rows: map.size, skipped, duplicates, error: null };
}

/**
 * A lazily-read title source: reads on first use, re-reads when the file's
 * mtime changes, and reports what it has (so a tool can say "titles file 3 days
 * old" rather than pretending). `fs` is injectable for tests; production uses
 * `node:fs`.
 */
export function createTitleSource({ path, fs, now = () => Date.now() } = {}) {
  let cache = null;
  const configured = Boolean(path);

  function load() {
    if (!configured) {
      return { map: new Map(), rows: 0, skipped: 0, duplicates: 0, error: 'titles_csv not configured', mtime: null };
    }
    let stat;
    try {
      stat = fs.statSync(path);
    } catch {
      cache = null;
      return { map: new Map(), rows: 0, skipped: 0, duplicates: 0, error: `titles_csv not found (${path})`, mtime: null };
    }
    if (cache && cache.mtime === stat.mtimeMs) return cache;
    let parsed;
    try {
      parsed = parseTitlesCsv(fs.readFileSync(path, 'utf8'));
    } catch (error) {
      cache = null;
      return {
        map: new Map(), rows: 0, skipped: 0, duplicates: 0,
        error: `titles_csv unreadable (${String(error && error.message ? error.message : error)})`,
        mtime: null,
      };
    }
    cache = { ...parsed, mtime: stat.mtimeMs, loadedAt: now() };
    return cache;
  }

  return {
    configured,
    path: configured ? path : null,
    /** The title for one key, or `undefined`. */
    get(key) {
      return load().map.get(normalizeTitleKey(key));
    },
    /** Force a re-read on the next access (tests, or an operator's reload). */
    refresh() {
      cache = null;
    },
    /**
     * `{configured, available, path, rows, skipped, duplicates, error, mtime,
     * ageMs}` — the metadata a tool reports beside the titles it attached,
     * never a guess. `ageMs` is the **file's** mtime age, not the data's.
     */
    stats() {
      const loaded = load();
      return {
        configured,
        available: configured && !loaded.error,
        path: configured ? path : null,
        rows: loaded.rows,
        skipped: loaded.skipped,
        duplicates: loaded.duplicates,
        error: loaded.error,
        mtime: loaded.mtime ? new Date(loaded.mtime).toISOString() : null,
        ageMs: loaded.mtime ? Math.max(0, now() - loaded.mtime) : null,
      };
    },
  };
}
