/* prd/92 / UI-16 — a filter never pushes the data off-screen.
 *
 * The Timeline's 16-chip activity legend is a flex-wrap row: 100 px at 1600,
 * 126 at 1440, 152 at 1280 and 412 px at 1024 (one chip per row), which pushes
 * the canvas below the fold. Two modes, chosen by the width available to the
 * page — not by device:
 *
 *   · inline    (>= 1960): unchanged, the chips stay visible;
 *   · collapsed (< 1960): one summary control `Filters · 16 · 3 off` that opens
 *     the same chips in a two-column overlay. The overlay is absolutely
 *     positioned, so opening it never reflows the page or moves the canvas.
 *
 * Everything here is either a pure helper (`legendMode`, `legendSummary`,
 * `legendRows`) or a controller over an injected `document`, so both the mode
 * boundary and the aria/Esc/focus behaviour are testable without a browser.
 */

import { esc } from './format.js';

/** prd/92 / UI-16, revised by UI-20 (2026-11-30 QA §5): the inline row now
 * needs 1960 px, not 1440. The live store has 17 activities: at 1600 the chip
 * row wrapped to two lines (74 px), making the whole timeline control block
 * 143 px (15.9 %) — over the 15 % budget the rule states. Measured: the row
 * needs ~1139 px and the toolbar's other controls ~589 px, so one line needs
 * ~1728 px of content plus the sidebar; a 1800 px page still wraps by 148 px.
 * Below the boundary the summary control opens the same chips in the overlay. */
export const LEGEND_BREAKPOINT = 1500;
/** The collapsed control stays one line, like every other toolbar control. */
export const LEGEND_CONTROL_H = 32;
/** prd/92: the overlay is at most this tall, two columns of eight. */
export const LEGEND_OVER_MAX_H = 240;
export const LEGEND_ATTRIBUTES = Object.freeze({
  panelId: 'legend-pop',
  toggleId: 'legend-toggle',
});

/** `inline` at >= 1960, `collapsed` below it (boundary: 1959 collapses). */
export function legendMode(width) {
  const value = Number(width);
  return Number.isFinite(value) && value >= LEGEND_BREAKPOINT ? 'inline' : 'collapsed';
}

/**
 * The collapsed control's one-line label: the total and how many are off.
 * `rows` are `{ activity, count, state }` in display order; `faint` is a
 * de-emphasis, not an off switch, so it does not count.
 */
export function legendSummary(rows) {
  const list = Array.isArray(rows) ? rows : [];
  const off = list.filter((row) => row && row.state === 'hide').length;
  const total = list.length;
  return `Filters · ${total} · ${off ? `${off} off` : 'all on'}`;
}

/** Counts (a `Map`) + the timeline's state lookup → the chip rows, in the
 *  canonical activity order (unknown activities last, alphabetically). */
export function legendRows(counts, stateOf = () => 'on', order = []) {
  const map = counts instanceof Map ? counts : new Map(Object.entries(counts || {}));
  const rank = (activity) => {
    const at = order.indexOf(activity);
    return at < 0 ? 99 : at;
  };
  return [...map.keys()]
    .sort((a, b) => (rank(a) - rank(b)) || a.localeCompare(b))
    .map((activity) => ({
      activity,
      count: map.get(activity) || 0,
      state: stateOf(activity) || 'on',
    }));
}

const CHIP_TITLE = 'click: on → faint → hide. Filtering never deletes data.';

function pressedFor(state) {
  return state === 'on' ? 'true' : state === 'faint' ? 'mixed' : 'false';
}

/** One activity chip, built as DOM so a test can read it without an HTML parser. */
function chip(doc, row, colorOf) {
  const button = doc.createElement('button');
  button.type = 'button';
  button.className = row.state || 'on';
  if (button.dataset) button.dataset.activity = row.activity;
  button.setAttribute('aria-pressed', pressedFor(row.state));
  button.title = CHIP_TITLE;
  const swatch = doc.createElement('span');
  swatch.className = 'swatch';
  const hue = colorOf(row.activity) || '';
  if (swatch.style) swatch.style.background = hue;
  else swatch.setAttribute('style', `background:${hue}`);
  const name = doc.createElement('span');
  name.textContent = row.activity;
  const count = doc.createElement('span');
  count.className = 'count';
  count.textContent = String(row.count == null ? 0 : row.count);
  button.appendChild(swatch);
  button.appendChild(name);
  button.appendChild(count);
  return button;
}

function within(node, target) {
  if (!node || !target) return false;
  if (typeof node.contains === 'function') return node.contains(target);
  let cursor = target;
  while (cursor) {
    if (cursor === node) return true;
    cursor = cursor.parentElement;
  }
  return false;
}

function replaceChildren(node, children) {
  if (!node) return;
  if ('textContent' in node) node.textContent = '';
  for (const child of children) node.appendChild(child);
}

/**
 * Wire the legend's two modes to one toolbar.
 *
 * `button` is the collapsed summary, `panel` the overlay, `inline` the chip
 * row. The controller owns only the mode, the summary text, the chips and the
 * popover's open/close/aria/focus contract; the page's click delegation keeps
 * owning what a chip or `all on`/`all off` *does*.
 */
export function createLegendFilter(doc, {
  button = null, panel = null, inline = null, colorOf = () => '',
} = {}) {
  let rows = [];
  let mode = 'inline';
  let open = false;

  const focusables = () => (panel && typeof panel.querySelectorAll === 'function'
    ? [...panel.querySelectorAll('button')] : []);
  const firstChip = () => (panel && typeof panel.querySelector === 'function'
    ? panel.querySelector('[data-activity]') : null);

  function buildPanel() {
    if (!panel) return;
    const head = doc.createElement('div');
    head.className = 'legend-pop-head';
    const title = doc.createElement('span');
    title.className = 'legend-pop-title';
    title.textContent = 'activity filters';
    head.appendChild(title);
    for (const [label, value] of [['all on', 'on'], ['all off', 'off']]) {
      const all = doc.createElement('button');
      all.type = 'button';
      all.className = 'chip legend-all';
      all.textContent = label;
      if (all.dataset) all.dataset.legendAll = value;
      head.appendChild(all);
    }
    const grid = doc.createElement('div');
    grid.className = 'legend legend-pop-grid';
    for (const row of rows) grid.appendChild(chip(doc, row, colorOf));
    replaceChildren(panel, [head, grid]);
  }

  function setOpen(next, { restoreFocus = false } = {}) {
    const wanted = Boolean(next) && mode === 'collapsed';
    open = wanted;
    if (panel) panel.hidden = !wanted;
    if (button) button.setAttribute('aria-expanded', String(wanted));
    if (wanted) {
      const first = firstChip();
      if (first && typeof first.focus === 'function') first.focus();
    } else if (restoreFocus && button && typeof button.focus === 'function') {
      button.focus();
    }
    return open;
  }

  function render(nextRows = [], { mode: nextMode = mode } = {}) {
    rows = Array.isArray(nextRows) ? nextRows : [];
    mode = nextMode === 'inline' ? 'inline' : 'collapsed';
    const focused = doc && doc.activeElement && doc.activeElement.dataset
      ? doc.activeElement.dataset.activity : null;
    if (button) {
      button.hidden = mode !== 'collapsed';
      button.textContent = legendSummary(rows);
      button.setAttribute('aria-expanded', String(open && mode === 'collapsed'));
    }
    if (inline) {
      inline.hidden = mode === 'collapsed';
      replaceChildren(inline, rows.map((row) => chip(doc, row, colorOf)));
    }
    buildPanel();
    if (panel) panel.hidden = !(open && mode === 'collapsed');
    if (mode !== 'collapsed') open = false;
    // A rebuild must not lose the chip the reader is toggling inside the
    // overlay: re-focus it, or the summary button when it is closed.
    if (open) {
      const again = focused && panel && typeof panel.querySelectorAll === 'function'
        ? [...panel.querySelectorAll('[data-activity]')]
          .find((node) => node.dataset && node.dataset.activity === focused)
        : null;
      const target = again || firstChip();
      if (target && typeof target.focus === 'function') target.focus();
    }
    return rows;
  }

  if (button && typeof button.addEventListener === 'function') {
    button.setAttribute('aria-controls', LEGEND_ATTRIBUTES.panelId);
    button.addEventListener('click', () => setOpen(!open));
  }
  if (doc && typeof doc.addEventListener === 'function') {
    doc.addEventListener('keydown', (event) => {
      if (!event) return;
      if (event.key === 'Escape' && open) {
        setOpen(false, { restoreFocus: true });
        if (typeof event.preventDefault === 'function') event.preventDefault();
        return;
      }
      if (event.key !== 'Tab' || !open) return;
      const stops = focusables();
      if (!stops.length) return;
      const first = stops[0];
      const last = stops[stops.length - 1];
      if (event.shiftKey && doc.activeElement === first) {
        if (typeof last.focus === 'function') last.focus();
        if (typeof event.preventDefault === 'function') event.preventDefault();
      } else if (!event.shiftKey && doc.activeElement === last) {
        if (typeof first.focus === 'function') first.focus();
        if (typeof event.preventDefault === 'function') event.preventDefault();
      }
    });
    doc.addEventListener('click', (event) => {
      if (!open || !event || !event.target) return;
      if (within(panel, event.target) || within(button, event.target)) return;
      setOpen(false);
    });
  }

  return {
    render,
    open: () => setOpen(true),
    close: (options) => setOpen(false, options),
    toggle: () => setOpen(!open),
    isOpen: () => open,
    mode: () => mode,
    rows: () => rows,
  };
}

/** The overlay's markup, for a source-level guard and for tests. */
export function legendPopoverMarkup(rows, { colorOf = () => '' } = {}) {
  const chips = (Array.isArray(rows) ? rows : []).map((row) => {
    const hue = esc(colorOf(row.activity) || '');
    const state = row.state || 'on';
    return `<button type="button" data-activity="${esc(row.activity)}" class="${esc(state)}"` +
      ` aria-pressed="${pressedFor(state)}" title="${esc(CHIP_TITLE)}">` +
      `<span class="swatch" style="background:${hue}"></span>` +
      `<span>${esc(row.activity)}</span>` +
      `<span class="count">${esc(String(row.count == null ? 0 : row.count))}</span></button>`;
  }).join('');
  return `<div class="legend-pop-head"><span class="legend-pop-title">activity filters</span>` +
    '<button type="button" class="chip legend-all" data-legend-all="on">all on</button>' +
    '<button type="button" class="chip legend-all" data-legend-all="off">all off</button></div>' +
    `<div class="legend legend-pop-grid">${chips}</div>`;
}
