/* One unit, one clock (prd/35; concepts.md §1).
 *
 * The contract this file pins:
 *   - `d` = 8 business hours = one working day, everywhere a duration is
 *     rendered (168 business hours is `21 d 0 h`, not `7 d`);
 *   - an elapsed wall-clock span is "calendar days", never `d`;
 *   - the two formatters never produce the same letter for different clocks.
 *
 * Run with: node --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  BUSINESS_DAY, DAY, HOUR, MINUTE, UNKNOWN, fmtAge, fmtBucket, fmtCalendarDays,
  fmtCalendarDuration, fmtCalendarHours, fmtCompact, fmtCount, fmtDuration, fmtHours,
} from '../format.js';

test('a day is 8 business hours: 168 bh is 21 d 0 h', () => {
  assert.equal(BUSINESS_DAY, 8 * HOUR);
  assert.equal(fmtDuration(168 * HOUR), '21 d 0 h');
  assert.equal(fmtHours(168), '21 d 0 h');
  // the old divisor rendered 168 h as "7 d" — that is the bug prd/35 fixes
  assert.notEqual(fmtHours(168), '7 d 0 h');
  assert.equal(fmtDuration(40 * HOUR), '5 d 0 h');      // one working week
  assert.equal(fmtDuration(8 * HOUR), '1 d 0 h');
  assert.equal(fmtDuration(72 * HOUR), '9 d 0 h');      // the 72 h target
  assert.equal(fmtDuration(9 * HOUR), '1 d 1 h');
  // under one working day it stays hours, never a fractional day
  assert.equal(fmtDuration(7 * HOUR + 30 * 60_000), '7 h 30 min');
});

test('a wall-clock span is "calendar days", never d', () => {
  assert.equal(fmtCalendarDuration(90 * DAY), '90 calendar days');
  assert.equal(fmtCalendarDuration(3 * DAY + 12 * HOUR), '3 calendar days 12 h');
  assert.equal(fmtCalendarDuration(DAY), '1 calendar day');
  assert.equal(fmtCalendarDuration(5 * HOUR), '5 h');
  // the letter `d` is reserved for business days; a calendar span never uses it
  for (const ms of [DAY, 7 * DAY, 90 * DAY, 400 * DAY]) {
    assert.doesNotMatch(fmtCalendarDuration(ms), /\b\d+ d\b/);
    assert.match(fmtCalendarDuration(ms), /calendar day/);
  }
  // the same 7-day span reads as 5 working days of business time, not "7 d"
  assert.equal(fmtCalendarDuration(7 * DAY), '7 calendar days');
  assert.equal(fmtHours(5 * 8), '5 d 0 h');
  assert.equal(fmtCalendarHours(7 * 24), '7 calendar days');
});

test('freshness and bucket widths also say "calendar"', () => {
  assert.equal(fmtAge(3 * DAY, 4 * DAY), '1 calendar day ago');
  assert.equal(fmtAge(2 * DAY, 5 * DAY), '3 calendar days ago');
  assert.equal(fmtBucket(DAY), '1 calendar day');
  assert.equal(fmtBucket(2 * DAY), '2 calendar days');
  assert.equal(fmtBucket(6 * HOUR), '6 h');
});

/* ------------------------------------------------- the rounding a reader sees */

test('an hour count is floored, and its minute remainder kept', () => {
  // 3 h 40 min is 3 h 40 min: rounding the hours up would print "4 h 40 min",
  // which is a duration that never happened.
  assert.equal(fmtCalendarDuration(3 * HOUR + 40 * MINUTE), '3 h 40 min');
  assert.equal(fmtCalendarDuration(23 * HOUR + 59 * MINUTE), '23 h 59 min');
});

test('fmtAge rounds the minutes and floors the hours', () => {
  const now = Date.parse('2026-11-22T05:00:00Z');
  assert.equal(fmtAge(now - 90_000, now), '2 min ago', '1.5 min rounds');
  assert.equal(fmtAge(now - 65_000, now), '1 min ago');
  // 3 d 15 h 30 min: whole days plus a rounded hour remainder, never a 4th day
  assert.equal(fmtAge(now - (3 * DAY + 15.5 * HOUR), now), '3 calendar days 16 h ago');
});

test('a bucket narrower than a minute still says one minute', () => {
  // `Math.max(1, ...)`: a 20-second bucket is one minute wide to a reader, not
  // a zero-width axis.
  assert.equal(fmtBucket(20_000), '1 min');
  assert.equal(fmtBucket(50_000), '1 min');
  assert.equal(fmtBucket(90_000), '2 min');
});

/* QA 2026-12-22: an absent value is not a zero, and a huge one is not `1e+21`.
 *
 * `fmtHours` was `fmtDuration((Number(hours) || 0) * HOUR)`, so `null`, `NaN`,
 * `undefined` and `-1` all rendered `0 min` — the strongest possible claim
 * ("nothing happened") for the case the data says nothing at all. The server's
 * own `human_hours(None)` renders `—`, and the table that reads these formatters
 * printed "≈0 min = 3 other open PRs × 0 min current wait" from two nulls.
 */
test('an absent duration is the unknown mark, never "0 min"', () => {
  for (const absent of [null, undefined, NaN, Infinity, -Infinity, '']) {
    assert.equal(fmtHours(absent), UNKNOWN, `fmtHours(${String(absent)})`);
    assert.equal(fmtDuration(absent), UNKNOWN, `fmtDuration(${String(absent)})`);
    assert.equal(fmtCalendarHours(absent), UNKNOWN, `fmtCalendarHours(${String(absent)})`);
    assert.equal(fmtCalendarDuration(absent), UNKNOWN, `fmtCalendarDuration(${String(absent)})`);
  }
  // a negative span is a broken measurement, not an instant one
  assert.equal(fmtHours(-1), UNKNOWN);
  assert.equal(fmtDuration(-5 * HOUR), UNKNOWN);
  assert.equal(fmtCalendarDuration(-5 * HOUR), UNKNOWN);
  // and a measured zero still says zero: 0 min is a fact when the data is 0
  assert.equal(fmtHours(0), '0 min');
  assert.equal(fmtDuration(0), '0 min');
  assert.equal(fmtCalendarHours(0), '0 min');
  // the numbers still work as numbers
  assert.equal(fmtHours('12'), '1 d 4 h');
});

test('an absent count or age is the unknown mark, not a NaN or a fake zero', () => {
  assert.equal(fmtCount(null), UNKNOWN);
  assert.equal(fmtCount(undefined), UNKNOWN);
  assert.equal(fmtCount(NaN), UNKNOWN);
  assert.equal(fmtCount(''), UNKNOWN);
  assert.equal(fmtCount(0), '0');
  assert.equal(fmtCount(-1), '-1');
  assert.equal(fmtAge(NaN), UNKNOWN);
  assert.equal(fmtAge(undefined), UNKNOWN);
  assert.equal(fmtCalendarDays(null), UNKNOWN);
  assert.equal(fmtCompact(null), UNKNOWN);
  assert.equal(fmtCompact(NaN), UNKNOWN);
  // a NaN never reaches the DOM as the word "NaN"
  for (const broken of [NaN, undefined, null]) {
    assert.doesNotMatch(fmtAge(broken), /NaN/);
    assert.doesNotMatch(fmtCount(broken), /NaN/);
  }
});

test('a huge count is written in digits, and a huge magnitude in its own unit', () => {
  // String(1e21) is "1e+21": an exponent in a table cell is not a population
  assert.equal(fmtCount(1e21), '1,000,000,000,000,000,000,000');
  assert.equal(fmtCount(1e15), '1,000,000,000,000,000');
  assert.equal(fmtCount(1234567), '1,234,567');
  // the compact ladder names the unit it divided by: 1e15 used to be "1000000000M"
  assert.equal(fmtCompact(999), '999');
  assert.equal(fmtCompact(1234), '1234');
  assert.equal(fmtCompact(12345), '12.3k');
  assert.equal(fmtCompact(1234567), '1.2M');
  assert.equal(fmtCompact(3.4e9), '3.4B');
  assert.equal(fmtCompact(1e15), '1000T');
  assert.doesNotMatch(fmtCompact(1e15), /M$/);
});
