/* The Trend line reads with the crosshair too (prd/90, UI-14).
 *
 * The chart had dots you had to hit (a 3 px target) and no keyboard path. The
 * crosshair makes the whole plot select an x: a vertical rule, a marker on the
 * series, and one readout — and the readout must be the *same string* as the
 * dot's `<title>`, including the metric's own unit (a ratio prints as 98.8 %,
 * not 0.988 "ratio").
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { TREND_PLOT, trendChart, trendGeometry, trendSamples } from '../trend.js';
import { crosshairAt, crosshairMarkers, crosshairReadout } from '../crosshair.js';

function payload() {
  const point = (label, value, extra = {}) => ({
    label, value, start: `${label}T00:00:00Z`, bucket_start: `${label}T00:00:00Z`, ...extra,
  });
  return {
    ok: true, available: true, metric: 'flow_efficiency', label: 'flow efficiency',
    unit: 'ratio', bucket: 'week',
    points: [
      point('2026-01-05', 0.5),
      point('2026-01-12', null),          // a gap: no sample, not a zero
      point('2026-01-19', 0.625),
      point('2026-01-26', 0.25, { in_progress: true }),
    ],
    summary: { change: 0.1 },
  };
}

test('one sample per measured bucket; a gap is not a sample', () => {
  const samples = trendSamples(payload());
  assert.equal(samples.length, 3);
  assert.deepEqual(samples.map((sample) => sample.at),
    ['2026-01-05', '2026-01-19', '2026-01-26'].map((day) => Date.parse(`${day}T00:00:00Z`)));
  // the crosshair covers the plot rect, not the whole SVG
  assert.equal(TREND_PLOT.left, 58);
  assert.equal(TREND_PLOT.right, 624);
});

test('the readout is the dot’s <title>, byte for byte, in the metric’s unit', () => {
  const data = payload();
  const chart = trendChart(data);
  for (const sample of trendSamples(data)) {
    const title = `<title>${sample.text}</title>`;
    assert.ok(chart.includes(title), `the dot lacks the crosshair's sentence: ${sample.text}`);
    assert.match(sample.text, /\d\.\d%/);   // ratio prints as a percentage
  }
  // and the hit carries that same string, so the readout cannot re-format it
  const hit = crosshairAt(trendSamples(data), trendSamples(data)[1].x);
  assert.equal(crosshairReadout(hit), trendSamples(data)[1].text);
  assert.equal(hit.text, trendSamples(data)[1].text);
});

test('the snapped x is the nearest bucket, never the pointer', () => {
  const samples = trendSamples(payload());
  for (const sample of samples) {
    for (const delta of [-20, -1, 0, 1, 20]) {
      const hit = crosshairAt(samples, sample.x + delta);
      assert.equal(hit.x, sample.x, `x=${sample.x}+${delta} snapped to ${hit.x}`);
    }
  }
  // outside the plot it clamps to the first / last sample
  assert.equal(crosshairAt(samples, -500).index, 0);
  assert.equal(crosshairAt(samples, 9999).index, samples.length - 1);
});

test('one marker on the series at the snapped x, with the series colour', () => {
  const samples = trendSamples(payload());
  const hit = crosshairAt(samples, samples[0].x);
  const markers = crosshairMarkers(hit);
  assert.equal(markers.length, 1);
  assert.equal(markers[0].id, 'value');
  assert.equal(markers[0].cx, samples[0].x);
  assert.equal(markers[0].cy, samples[0].values[0].y);
});

test('the chart markup carries the overlay, the readout and its aria link', () => {
  const chart = trendChart(payload());
  assert.match(chart, /data-crosshair-chart="trend"/);
  assert.match(chart, /data-crosshair-svg="1"/);
  assert.match(chart, /class="crosshair-overlay"/);
  assert.match(chart, /data-crosshair-readout="1"/);
  assert.match(chart, /aria-describedby="trend-readout"/);
  assert.match(chart, /aria-live="polite"/);
});

test('the geometry the wiring uses is the one the chart drew', () => {
  const data = payload();
  const geometry = trendGeometry(data);
  const samples = trendSamples(data);
  const measured = geometry.points.filter((entry) => entry.y != null);
  assert.equal(samples.length, measured.length);
  assert.deepEqual(samples.map((sample) => sample.x), measured.map((entry) => entry.x));
  assert.deepEqual(samples.map((sample) => sample.values[0].y), measured.map((entry) => entry.y));
});
