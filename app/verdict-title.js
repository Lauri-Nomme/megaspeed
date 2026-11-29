/* The Overview verdict sentence, with the key's title (UI-1).
 *
 * The 2026-11-29 QA pass left the card's own sentence printing
 * `#11021 (DEMO-58511)` while every list cell had learned to render the title.
 * `verdict.js` cannot do this itself: it is also the Markdown export's renderer,
 * and prd/80 rule 4/6 keeps every export renderer from ever reaching for a title
 * (`app/test/prd80-titles.test.mjs`). So the *sentence* stays verdict.js's plain
 * text and only this on-screen variant knows the cache exists — the caller
 * injects the rendered sentence into the card (`verdictCard(..., { sentence })`).
 *
 * The key goes through `ticketLink(titles: 'inline')` — the same `rowLabel` /
 * `titledLabelMarkup` path every list cell and rung item uses, so the prefix
 * strip, the clipping, the `data-ticket` popover and the native `KEY — title`
 * tooltip cannot drift. A first paint before the cache read renders the plain
 * key; the post-render annotation pass fills the label in.
 *
 * With titles off — or with no cached title for the key — the sentence is
 * `constraintSentence()` escaped, byte for byte: the pre-fix output.
 *
 * Tested by `app/test/ui-rules-leftovers.test.mjs`.
 */

import { esc } from './format.js';
import { constraintSentence, oldestItem } from './verdict.js';
import { titleEntry, visibleTitlePrefix } from './titles.js';
import { ticketLink } from './tickets.js';

export function constraintSentenceMarkup(verdict, { base = '', titles = null } = {}) {
  const plain = esc(constraintSentence(verdict));
  const oldest = oldestItem(verdict);
  if (!titles || !oldest || !oldest.key || !titleEntry(titles, oldest.key)) return plain;
  // The page's visible prefix, computed over the titles this sentence shows —
  // the same detection `paintTitles()` runs over the page, so the baked label
  // and the later re-annotation agree.
  const prefix = visibleTitlePrefix([oldest.key], titles);
  const link = ticketLink(oldest.key, {
    base, titles: 'inline', titleMap: titles, prefix,
  });
  if (!link) return plain;
  // The token as the plain sentence spells it: `#60 (KEY)` with a PR, else `KEY`.
  // A replacer function, never a `$`-bearing replacement string: a title is data.
  const token = oldest.pr ? `(${oldest.key})` : oldest.key;
  if (!plain.includes(token)) return plain;
  return plain.replace(token, () => (oldest.pr ? `(${link})` : link));
}
