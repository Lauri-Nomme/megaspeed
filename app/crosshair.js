/* The crosshair (prd/90, ui-rules UI-14): a line chart is read by selecting an
 * **x**, not by hitting a dot.
 *
 * One helper, every line/step chart. The chart's builder draws three things and
 * this module owns them:
 *
 *   - `crosshairSvgMarkup`  the transparent overlay over the whole **plot rect**
 *     (the only pointer target), one coloured dot per series and the resting
 *     marker on the last sample;
 *   - `crosshairAt`         snaps an x to the nearest sample and returns the
 *     series that actually have a value there — never an interpolated one;
 *   - `wireCrosshair`       the one DOM layer: `pointermove`/`pointerleave`,
 *     touch drag, ←/→/Home/End/Esc, and a cached plot rect so the move handler
 *     never lays out. It moves a rule, the circles' `cx`/`cy` and the readout's
 *     text — it never re-renders the SVG.
 *
 * The readout sentence is built by `crosshairSentence`, the **same formatter**
 * the per-point `<title>` uses, so a tooltip and the crosshair box cannot
 * disagree about `27 Nov · scope 61 pts · done 38 of 61 stories`.
 *
 * Pure except for `wireCrosshair`, which takes whatever DOM the caller has:
 * `node --test` drives it with a stub (the render counter never moves).
 */

import { esc, fmtDay } from './format.js';

/** UI-14: the circle at an intersection, and its surface ring. */
export const CROSSHAIR_RADIUS = 4;
export const CROSSHAIR_RING = 1.5;

/** The word a readout prints for a chart unit (`stories` / `points`). */
export function crosshairUnit(unit) {
  if (unit === 'points' || unit === 'pts') return 'pts';
  if (unit === 'stories' || unit === 'story') return 'stories';
  return String(unit == null ? '' : unit);
}

function num(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

/**
 * The one sentence: `<day> · <label> <value>[ of <total>] <unit> · …`.
 *
 * `burnupPoints` bakes it into every `<title>`/aria-label/text line and
 * `crosshairReadout` rebuilds it for the hit, so the two are byte-identical by
 * construction. A value with `value == null` is not a series at this x and is
 * skipped, never printed as zero.
 */
export function crosshairSentence(at, values) {
  const clauses = [];
  for (const value of values || []) {
    if (!value || value.value == null) continue;
    const label = value.label ? `${value.label} ` : '';
    const of = value.of == null ? '' : ` of ${num(value.of)}`;
    const unit = crosshairUnit(value.unit);
    clauses.push(`${label}${num(value.value)}${of}${unit ? ` ${unit}` : ''}`);
  }
  const day = at == null ? 'no date' : fmtDay(at);
  return clauses.length ? `${day} · ${clauses.join(' · ')}` : day;
}

/** The readout string for a sample/hit — the same formatter as the `<title>`. */
export function crosshairReadout(sample) {
  if (!sample) return '';
  if (sample.text != null) return sample.text;
  return crosshairSentence(sample.at, sample.values);
}

const present = (value) => value && value.value != null && value.y != null;

/**
 * Snap `x` (viewBox units) to the nearest sample.
 *
 * Returns `{index, x, at, values}` where `values` are only the series with a
 * value at that sample, each carrying its own `y` and colour token. `plot` is
 * accepted so the caller passes the same rect the overlay covers; the snap is
 * to the sample, never to the pointer, so a sparse chart still reads exactly.
 */
export function crosshairAt(samples, x, plot = null) {
  const list = samples || [];
  const at = Number(x);
  if (!list.length || !Number.isFinite(at)) return null;
  const low = plot && Number.isFinite(plot.left) ? plot.left : -Infinity;
  const high = plot && Number.isFinite(plot.right) ? plot.right : Infinity;
  const target = Math.max(low, Math.min(high, at));
  let best = 0;
  let bestDistance = Infinity;
  for (let index = 0; index < list.length; index += 1) {
    const sample = list[index];
    if (!sample || !Number.isFinite(sample.x)) continue;
    const distance = Math.abs(sample.x - target);
    // strictly nearer: an exact midpoint keeps the earlier sample
    if (distance < bestDistance) {
      bestDistance = distance;
      best = index;
    }
  }
  const sample = list[best];
  if (!sample || !Number.isFinite(sample.x)) return null;
  return {
    index: best,
    x: sample.x,
    at: sample.at,
    // A chart that formats its own sentence (the trend's unit, a burn-up's
    // "done 38 of 61 stories") carries it on the sample; the readout prints it
    // verbatim so the tooltip and the crosshair cannot disagree.
    text: sample.text == null ? null : String(sample.text),
    values: (sample.values || []).filter(present).map((value) => ({ ...value })),
  };
}

/** One coloured circle per present series at the snapped x. */
export function crosshairMarkers(hit) {
  if (!hit) return [];
  return (hit.values || []).filter(present).map((value) => ({
    id: value.id,
    color: value.color,
    cx: hit.x,
    cy: value.y,
    r: CROSSHAIR_RADIUS,
    ring: CROSSHAIR_RING,
  }));
}

/**
 * Where the readout sits: the plot's top-left, flipped to the other side of the
 * rule near the right edge and above the plot when the series are high enough
 * that the box would cover them.
 */
export function crosshairPlacement(hit, plot) {
  if (!hit || !plot) return null;
  const width = Math.max(1, plot.right - plot.left);
  const height = Math.max(1, plot.bottom - plot.top);
  const flipX = hit.x > plot.left + width * 0.55;
  let top = Infinity;
  for (const value of hit.values || []) {
    if (Number.isFinite(value.y)) top = Math.min(top, value.y);
  }
  const flipY = Number.isFinite(top) && top < plot.top + height * 0.22;
  return {
    x: hit.x,
    y: flipY ? plot.bottom : plot.top,
    flipX,
    flipY,
  };
}

/**
 * The SVG fragment both charts append last: the crosshair layer (rule, one dot
 * per series, the resting last-sample marker) and the transparent overlay that
 * covers the **plot rect**. `series` is `[{id, color}]`; `last` is
 * `{x, y, color}` for the marker that survives `pointerleave`.
 */
export function crosshairSvgMarkup({
  plot, series = [], last = null, label = '', describedBy = null,
} = {}) {
  if (!plot) return '';
  const box = `x="${plot.left}" y="${plot.top}"`
    + ` width="${plot.right - plot.left}" height="${plot.bottom - plot.top}"`;
  const dots = series.map((item) => `<circle class="crosshair-dot"`
    + ` data-crosshair-dot="${esc(item.id)}" cx="${plot.left}" cy="${plot.bottom}"`
    + ` r="${CROSSHAIR_RADIUS}" style="fill:${esc(item.color)}"`
    + ` stroke="var(--bg-surface)" stroke-width="${CROSSHAIR_RING}"`
    + ` visibility="hidden"></circle>`).join('');
  const resting = last
    ? `<circle class="crosshair-last" data-crosshair-last="1"`
      + ` cx="${Number(last.x).toFixed(1)}" cy="${Number(last.y).toFixed(1)}" r="3.5"`
      + ` style="fill:${esc(last.color)}" stroke="var(--bg-surface)"`
      + ` stroke-width="${CROSSHAIR_RING}"></circle>`
    : '';
  return `<g class="crosshair-layer" data-crosshair-layer="1" data-active="0"`
    + ` visibility="hidden" aria-hidden="true">`
    + `<line class="crosshair-rule" data-crosshair-rule="1" x1="${plot.left}"`
    + ` y1="${plot.top}" x2="${plot.left}" y2="${plot.bottom}"`
    + ` visibility="hidden"></line>${dots}${resting}</g>`
    + `<rect class="crosshair-overlay" data-crosshair-overlay="1" ${box}`
    + ` fill="transparent" pointer-events="all" tabindex="0" role="group"`
    + ` aria-label="${esc(label)}"`
    + `${describedBy ? ` aria-describedby="${esc(describedBy)}"` : ''}></rect>`;
}

/** The `aria-live` box the readout writes into (pinned over the chart). */
export function crosshairReadoutMarkup(id) {
  return `<p class="crosshair-readout" id="${esc(id)}" data-crosshair-readout="1"`
    + ` data-active="0" data-flip-x="0" data-flip-y="0" aria-live="polite"></p>`;
}

const attr = (element, name, value) => {
  if (element && element.setAttribute) element.setAttribute(name, String(value));
};

/**
 * Wire one chart. `geometry` is `{plot, samples}` (samples from the chart's
 * builder), `readout` the `aria-live` element. Returns a handle the tests drive
 * directly (`moveTo`, `step`, `clear`) and the caller can `destroy()`.
 *
 * The plot rect is read once and cached; `resize`/`ResizeObserver` invalidate
 * it, never the move handler.
 */
export function wireCrosshair(svg, geometry, { readout = null } = {}) {
  if (!svg || !geometry || !geometry.plot) return null;
  const plot = geometry.plot;
  const samples = geometry.samples || [];
  const target = svg.querySelector('[data-crosshair-overlay]');
  const layer = svg.querySelector('[data-crosshair-layer]');
  const rule = svg.querySelector('[data-crosshair-rule]');
  const dots = new Map();
  const dotNodes = svg.querySelectorAll ? svg.querySelectorAll('[data-crosshair-dot]') : [];
  for (const node of dotNodes) {
    if (node && node.getAttribute) dots.set(node.getAttribute('data-crosshair-dot'), node);
  }
  const resting = svg.querySelector('[data-crosshair-last]');
  let cached = null;
  let selected = -1;
  let active = false;
  let dragging = false;
  let destroyed = false;

  const invalidate = () => {
    cached = null;
  };

  const plotBox = () => {
    if (cached) return cached;
    if (!target || !target.getBoundingClientRect) return null;
    const box = target.getBoundingClientRect();
    if (!box || !box.width) return null;
    cached = { left: box.left, top: box.top, width: box.width, height: box.height };
    return cached;
  };

  const userX = (clientX) => {
    const box = plotBox();
    if (!box) return null;
    return plot.left
      + ((clientX - box.left) / box.width) * (plot.right - plot.left);
  };

  const hide = () => {
    active = false;
    selected = -1;
    attr(layer, 'data-active', '0');
    attr(layer, 'visibility', 'hidden');
    attr(rule, 'visibility', 'hidden');
    for (const node of dots.values()) attr(node, 'visibility', 'hidden');
    attr(resting, 'visibility', 'visible');
    if (readout) {
      readout.textContent = '';
      attr(readout, 'data-active', '0');
    }
  };

  const paint = (hit) => {
    if (!hit) {
      hide();
      return null;
    }
    active = true;
    selected = hit.index;
    attr(layer, 'data-active', '1');
    attr(layer, 'visibility', 'visible');
    attr(rule, 'visibility', 'visible');
    attr(rule, 'x1', Number(hit.x).toFixed(1));
    attr(rule, 'x2', Number(hit.x).toFixed(1));
    const seen = new Set();
    for (const value of hit.values) {
      if (!seen.has(value.id) && dots.has(value.id)) {
        const node = dots.get(value.id);
        attr(node, 'cx', Number(hit.x).toFixed(1));
        attr(node, 'cy', Number(value.y).toFixed(1));
        attr(node, 'visibility', 'visible');
      }
      seen.add(value.id);
    }
    for (const [id, node] of dots) {
      if (!seen.has(id)) attr(node, 'visibility', 'hidden');
    }
    attr(resting, 'visibility', 'hidden');
    if (readout) {
      const place = crosshairPlacement(hit, plot);
      readout.textContent = crosshairReadout(hit);
      attr(readout, 'data-active', '1');
      attr(readout, 'data-flip-x', place && place.flipX ? '1' : '0');
      attr(readout, 'data-flip-y', place && place.flipY ? '1' : '0');
      if (readout.style && place) {
        // percentages are of the chart box (the SVG), not of the plot rect:
        // `plot.width`/`height` are the viewBox, so the box lands on the rule
        const chartWidth = Number.isFinite(plot.width) ? plot.width : plot.right;
        const chartHeight = Number.isFinite(plot.height) ? plot.height : plot.bottom;
        readout.style.left = `${((place.x / Math.max(1, chartWidth)) * 100).toFixed(3)}%`;
        readout.style.top = `${((place.y / Math.max(1, chartHeight)) * 100).toFixed(3)}%`;
      }
    }
    return hit;
  };

  const select = (index) => {
    if (!samples.length) return null;
    const bounded = Math.max(0, Math.min(samples.length - 1, index));
    return paint(crosshairAt(samples, samples[bounded].x, plot));
  };

  const step = (delta) => {
    if (!samples.length) return null;
    if (selected < 0) return select(delta > 0 ? 0 : samples.length - 1);
    return select(selected + delta);
  };

  const moveTo = (x) => paint(crosshairAt(samples, x, plot));

  const moveClientX = (clientX) => {
    const x = userX(clientX);
    return x == null ? null : moveTo(x);
  };

  const onPointerMove = (event) => {
    if (event.pointerType === 'touch' && !dragging) return;
    moveClientX(event.clientX);
  };
  const onPointerDown = (event) => {
    dragging = true;
    if (target && target.setPointerCapture && event.pointerId != null) {
      try {
        target.setPointerCapture(event.pointerId);
      } catch {
        // a stub or a browser that refuses capture: scrubbing still works
      }
    }
    moveClientX(event.clientX);
  };
  const onPointerUp = (event) => {
    dragging = false;
    // a touch drag that ends outside the plot is a tap outside: it clears
    const box = plotBox();
    if (box && Number.isFinite(event && event.clientX)) {
      const outsideX = event.clientX < box.left || event.clientX > box.left + box.width;
      const outsideY = Number.isFinite(event.clientY)
        && (event.clientY < box.top || event.clientY > box.top + box.height);
      if (outsideX || outsideY) hide();
    }
  };
  const onPointerLeave = () => {
    if (!dragging) hide();
  };
  const onPointerCancel = () => {
    dragging = false;
    hide();
  };
  const onBlur = () => {
    hide();
  };
  const onKeydown = (event) => {
    const key = event.key;
    if (key !== 'ArrowRight' && key !== 'ArrowLeft' && key !== 'Home'
      && key !== 'End' && key !== 'Escape') return;
    if (event.preventDefault) event.preventDefault();
    if (key === 'Escape') hide();
    else if (key === 'Home') select(0);
    else if (key === 'End') select(samples.length - 1);
    else step(key === 'ArrowRight' ? 1 : -1);
  };

  const listen = (element, type, handler, options) => {
    if (element && element.addEventListener) element.addEventListener(type, handler, options);
    return () => {
      if (element && element.removeEventListener) element.removeEventListener(type, handler, options);
    };
  };

  const offs = [];
  if (target) {
    offs.push(listen(target, 'pointermove', onPointerMove));
    offs.push(listen(target, 'pointerdown', onPointerDown));
    offs.push(listen(target, 'pointerup', onPointerUp));
    offs.push(listen(target, 'pointerleave', onPointerLeave));
    offs.push(listen(target, 'pointercancel', onPointerCancel));
    offs.push(listen(target, 'blur', onBlur));
    offs.push(listen(target, 'keydown', onKeydown));
  }
  const host = svg.ownerDocument && svg.ownerDocument.defaultView;
  if (host && host.addEventListener) offs.push(listen(host, 'resize', invalidate));
  let observer = null;
  const Observer = typeof ResizeObserver === 'function' ? ResizeObserver : null;
  if (Observer) {
    observer = new Observer(invalidate);
    observer.observe(svg);
  }

  hide();

  return {
    samples,
    plot,
    moveTo,
    moveClientX,
    select,
    step,
    clear: hide,
    invalidate,
    destroy() {
      if (destroyed) return;
      destroyed = true;
      for (const off of offs) off();
      if (observer) observer.disconnect();
      hide();
    },
    get active() {
      return active;
    },
    get index() {
      return selected;
    },
  };
}
