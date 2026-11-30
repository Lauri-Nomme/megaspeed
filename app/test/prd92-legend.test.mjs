/* prd/92 / UI-16 — the activity legend never pushes the canvas off-screen.
 *
 * Measured on the live page: 16 chips are 100 px tall at 1600, 126 at 1440,
 * 152 at 1280 and 412 px at 1024 (one chip per row, toolbar 425), so the
 * canvas starts below the fold. The rule is two modes: inline from 1960 (UI-20
 * revised the 1440 boundary; the live 17-chip row needs the wider page), a
 * one-line `Filters · 16 · 3 off` control below it that opens the same chips
 * in a two-column overlay.
 *
 * The controller is exercised against a minimal fake DOM (the same technique
 * as the titles popover): mode, summary, all 16 chips, aria-expanded, Esc +
 * focus return, outside click and Tab cycling.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  LEGEND_BREAKPOINT, LEGEND_OVER_MAX_H, createLegendFilter, legendMode,
  legendPopoverMarkup, legendRows, legendSummary,
} from '../legend.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/* ------------------------------------------------------------- fake DOM -- */

function matches(el, selector) {
  if (selector === 'button') return el.tagName === 'BUTTON';
  if (selector === '[data-activity]') return typeof (el.dataset && el.dataset.activity) === 'string';
  if (selector === '[data-legend-all]') return typeof (el.dataset && el.dataset.legendAll) === 'string';
  return false;
}

function descendants(node) {
  const out = [];
  for (const child of node.children || []) out.push(child, ...descendants(child));
  return out;
}

function fakeElement(doc, tag) {
  const el = {
    ownerDocument: doc,
    tagName: String(tag).toUpperCase(),
    className: '',
    children: [],
    dataset: {},
    attrs: {},
    style: {},
    hidden: false,
    parentElement: null,
    _text: '',
    get textContent() {
      return this.children.length
        ? this.children.map((child) => child.textContent || '').join('')
        : this._text;
    },
    set textContent(value) {
      this._text = String(value);
      this.children = [];
    },
    setAttribute(name, value) { this.attrs[String(name)] = String(value); },
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; },
    appendChild(child) {
      child.parentElement = this;
      this.children.push(child);
      return child;
    },
    querySelector(selector) {
      return descendants(this).find((node) => matches(node, selector)) || null;
    },
    querySelectorAll(selector) {
      return descendants(this).filter((node) => matches(node, selector));
    },
    contains(node) {
      let cursor = node;
      while (cursor) {
        if (cursor === this) return true;
        cursor = cursor.parentElement;
      }
      return false;
    },
    focus() { doc.activeElement = this; },
    addEventListener(name, fn) { (this.events[name] ||= []).push(fn); },
    events: {},
  };
  return el;
}

function fakeDoc() {
  const doc = {
    activeElement: null,
    listeners: {},
    createElement: (tag) => fakeElement(doc, tag),
    addEventListener(name, fn) { (doc.listeners[name] ||= []).push(fn); },
    dispatch(name, event) {
      for (const fn of doc.listeners[name] || []) fn(event);
    },
  };
  return doc;
}

function fixture(count = 16) {
  const doc = fakeDoc();
  const button = fakeElement(doc, 'button');
  const inline = fakeElement(doc, 'div');
  const panel = fakeElement(doc, 'div');
  const filter = createLegendFilter(doc, {
    button, panel, inline, colorOf: (activity) => `hue:${activity}`,
  });
  const rows = Array.from({ length: count }, (_, index) => ({
    activity: index === 0 ? 'pr_opened' : `act_${index}`,
    count: index * 7,
    state: 'on',
  }));
  return { doc, button, inline, panel, filter, rows };
}

/* ----------------------------------------------------------- the helpers -- */

test('prd/92: the boundary is 1500 — inline at 1600, collapsed below (UI-20)', () => {
  // Measured after the phase legend became one line, on the live page:
  //   inline at 1600 → control block 113 px (12.6 % of a 900 px viewport)
  //   inline at 1440 → 139 px (15.4 %), just over UI-20's ~15 %
  // So 1960 was over-conservative: it removed the chips at 1600 for no budget
  // reason. 1500 keeps them on a normal large screen and collapses at 1440.
  assert.equal(LEGEND_BREAKPOINT, 1500);
  assert.equal(legendMode(2000), 'inline');
  assert.equal(legendMode(1600), 'inline');
  assert.equal(legendMode(1500), 'inline');
  assert.equal(legendMode(1499), 'collapsed');
  assert.equal(legendMode(1440), 'collapsed');
  assert.equal(legendMode(1280), 'collapsed');
  assert.equal(legendMode(1024), 'collapsed');
  assert.equal(legendMode(0), 'collapsed');
  assert.equal(legendMode(undefined), 'collapsed');
});

test('prd/92: the summary counts the activities switched off', () => {
  const rows = Array.from({ length: 16 }, (_, index) => ({
    activity: `act_${index}`, count: index, state: 'on',
  }));
  assert.equal(legendSummary(rows), 'Filters · 16 · all on');
  rows[2].state = 'hide';
  assert.equal(legendSummary(rows), 'Filters · 16 · 1 off');
  rows[5].state = 'hide';
  rows[9].state = 'hide';
  assert.equal(legendSummary(rows), 'Filters · 16 · 3 off');
  // faint is de-emphasis, not off
  rows[2].state = 'faint';
  rows[5].state = 'faint';
  rows[9].state = 'faint';
  assert.equal(legendSummary(rows), 'Filters · 16 · all on');
  for (const row of rows) row.state = 'hide';
  assert.equal(legendSummary(rows), 'Filters · 16 · 16 off');
  assert.equal(legendSummary([]), 'Filters · 0 · all on');
});

test('prd/92: the rows are the canonical activity order, with their counts', () => {
  const counts = new Map([['pr_merged', 4], ['pr_opened', 9], ['zz_custom', 1]]);
  const rows = legendRows(counts, (activity) => (activity === 'pr_merged' ? 'hide' : 'on'),
    ['pr_opened', 'pr_pushed', 'pr_merged']);
  assert.deepEqual(rows.map((row) => row.activity), ['pr_opened', 'pr_merged', 'zz_custom']);
  assert.deepEqual(rows.map((row) => row.count), [9, 4, 1]);
  assert.equal(rows[1].state, 'hide');
  assert.equal(legendRows(new Map()).length, 0);
});

/* ------------------------------------------------------------- behaviour -- */

test('prd/92: collapsed is one control, and the overlay lists all 16 chips', () => {
  const { button, inline, panel, filter, rows } = fixture();
  filter.render(rows, { mode: 'collapsed' });
  assert.equal(button.hidden, false);
  assert.equal(inline.hidden, true);
  assert.equal(button.textContent, 'Filters · 16 · all on');
  assert.equal(button.getAttribute('aria-expanded'), 'false');
  assert.equal(panel.hidden, true);

  const chips = panel.querySelectorAll('[data-activity]');
  assert.equal(chips.length, 16, 'all 16 activities are in the popover');
  assert.deepEqual(chips.map((chip) => chip.textContent), rows.map(
    (row) => `${row.activity}${row.count}`,
  ));
  assert.equal(panel.querySelectorAll('[data-legend-all]').length, 2);

  rows[1].state = 'hide';
  rows[3].state = 'hide';
  rows[8].state = 'hide';
  filter.render(rows, { mode: 'collapsed' });
  assert.equal(button.textContent, 'Filters · 16 · 3 off');
});

test('prd/92: the overlay is a dialog; opening flips aria-expanded and focuses a chip', () => {
  const { doc, button, panel, filter, rows } = fixture();
  filter.render(rows, { mode: 'collapsed' });
  assert.equal(filter.open(), true);
  assert.equal(panel.hidden, false);
  assert.equal(button.getAttribute('aria-expanded'), 'true');
  assert.equal(doc.activeElement, panel.querySelector('[data-activity]'));

  // Tab from the last stop cycles back to the first
  const stops = panel.querySelectorAll('button');
  stops[stops.length - 1].focus();
  let prevented = false;
  doc.dispatch('keydown', {
    key: 'Tab', shiftKey: false, target: stops[stops.length - 1],
    preventDefault() { prevented = true; },
  });
  assert.equal(doc.activeElement, stops[0]);
  assert.equal(prevented, true);
});

test('prd/92: Esc closes the overlay and returns focus to the control', () => {
  const { doc, button, panel, filter, rows } = fixture();
  filter.render(rows, { mode: 'collapsed' });
  filter.open();
  assert.equal(filter.isOpen(), true);
  doc.dispatch('keydown', { key: 'Escape', target: panel, preventDefault() {} });
  assert.equal(filter.isOpen(), false);
  assert.equal(panel.hidden, true);
  assert.equal(button.getAttribute('aria-expanded'), 'false');
  assert.equal(doc.activeElement, button);
});

test('prd/92: a click outside closes; a click inside keeps it open', () => {
  const { doc, panel, filter, rows } = fixture();
  filter.render(rows, { mode: 'collapsed' });
  filter.open();
  doc.dispatch('click', { target: panel.querySelector('[data-activity]') });
  assert.equal(filter.isOpen(), true);
  const outside = fakeElement(doc, 'div');
  doc.dispatch('click', { target: outside });
  assert.equal(filter.isOpen(), false);
});

test('prd/92: inline keeps the chips where they were, and opening is a no-op', () => {
  const { button, inline, panel, filter, rows } = fixture();
  filter.render(rows, { mode: 'inline' });
  assert.equal(button.hidden, true);
  assert.equal(inline.hidden, false);
  assert.equal(inline.querySelectorAll('[data-activity]').length, 16);
  assert.equal(panel.hidden, true);
  assert.equal(filter.open(), false);
  assert.equal(filter.isOpen(), false);
});

test('prd/92: the popover markup has one chip per activity and both all controls', () => {
  const rows = Array.from({ length: 16 }, (_, index) => ({
    activity: `act_${index}`, count: index, state: 'on',
  }));
  const html = legendPopoverMarkup(rows, { colorOf: () => '' });
  assert.equal((html.match(/data-activity=/g) || []).length, 16);
  assert.equal((html.match(/data-legend-all=/g) || []).length, 2);
  assert.match(html, /class="legend legend-pop-grid"/);
});

/* ------------------------------------------------------------- the wiring */

test('prd/92: the toolbar keeps the two hosts and the dialog contract', () => {
  const html = read('index.html');
  assert.match(html, /id="legend-toggle"[\s\S]{0,200}aria-expanded="false" aria-controls="legend-pop" hidden/);
  assert.match(html, /<div class="legend" id="legend"/);
  assert.match(html, /<div class="legend-pop" id="legend-pop" role="dialog" aria-label="activity filters" hidden>/);
  const main = read('main.js');
  assert.match(main, /createLegendFilter\(document/);
  assert.match(main, /legendMode\(legendWidth\(\)\)/);
  assert.match(main, /closest\('\[data-legend-all\]'\)/);
});

test('prd/92: the collapsed control is one line and the overlay is an overlay', () => {
  const css = read('style.css');
  const toggle = /\.legend-toggle \{([^}]*)\}/.exec(css);
  assert.ok(toggle, 'no .legend-toggle rule');
  assert.match(toggle[1], /height:\s*calc\(var\(--control-h\) - 2px\)/);
  assert.match(toggle[1], /max-height:\s*32px/);
  assert.match(toggle[1], /white-space:\s*nowrap/);
  const pop = /\.legend-pop \{([^}]*)\}/.exec(css);
  assert.ok(pop, 'no .legend-pop rule');
  assert.match(pop[1], /position:\s*absolute/);
  assert.match(pop[1], /top:\s*calc\(100% \+ 4px\)/);
  assert.match(pop[1], /max-height:\s*240px/);
  assert.equal(LEGEND_OVER_MAX_H, 240);
  const grid = /\.legend-pop \.legend \{([^}]*)\}/.exec(css);
  assert.ok(grid, 'no two-column grid rule');
  assert.match(grid[1], /grid-template-columns:\s*minmax\(0, 1fr\) minmax\(0, 1fr\)/);
});
