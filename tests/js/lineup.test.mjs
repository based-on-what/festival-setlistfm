import { test } from 'node:test';
import assert from 'node:assert/strict';

import { planImport, parseLinks } from '../../static/components/lineup-import.js';
import { ArtistStore } from '../../static/store.js';

const fest = (setlistId) => ({ setlist_id: setlistId, label: `Fest ${setlistId}` });
const artist = (n, { mbid = `mbid-${n}`, festival = null } = {}) =>
  ({ id: mbid || `Band ${n}`, mbid, name: `Band ${n}`, festival });
const names = (list) => list.map(a => a.name);

// --- planImport ---

test('new artists fit under the cap in import order', () => {
  const plan = planImport([artist(1)], [artist(2), artist(3)], 100);
  assert.deepEqual(names(plan.fresh), ['Band 2', 'Band 3']);
  assert.deepEqual(plan.overflow, []);
  assert.deepEqual(plan.duplicates, []);
});

test('artists beyond the cap go to overflow, never rejected as a whole', () => {
  const existing = Array.from({ length: 98 }, (_, i) => artist(i));
  const incoming = [artist(200), artist(201), artist(202), artist(203)];
  const plan = planImport(existing, incoming, 100);
  assert.deepEqual(names(plan.fresh), ['Band 200', 'Band 201']);
  assert.deepEqual(names(plan.overflow), ['Band 202', 'Band 203']);
});

test('a full lineup sends every new artist to overflow', () => {
  const existing = Array.from({ length: 100 }, (_, i) => artist(i));
  const plan = planImport(existing, [artist(500)], 100);
  assert.deepEqual(plan.fresh, []);
  assert.deepEqual(names(plan.overflow), ['Band 500']);
});

test('an artist already in the lineup is a duplicate, matched by mbid', () => {
  const existing = [artist(1, { festival: fest('aaaa') })];
  const incoming = [artist(1, { festival: fest('bbbb') }), artist(2)];
  const plan = planImport(existing, incoming, 100);
  assert.equal(plan.duplicates.length, 1);
  assert.equal(plan.duplicates[0].existing.festival.setlist_id, 'aaaa');
  assert.equal(plan.duplicates[0].incoming.festival.setlist_id, 'bbbb');
  assert.deepEqual(names(plan.fresh), ['Band 2']);
});

test('duplicates do not use up lineup slots', () => {
  const existing = Array.from({ length: 99 }, (_, i) => artist(i));
  const plan = planImport(existing, [artist(0), artist(1), artist(300)], 100);
  assert.equal(plan.duplicates.length, 2);
  assert.deepEqual(names(plan.fresh), ['Band 300']);
  assert.deepEqual(plan.overflow, []);
});

test('name is the fallback identity when one side has no mbid', () => {
  const existing = [artist(1, { mbid: null })];
  const plan = planImport(existing, [{ ...artist(1), name: ' band 1 ' }], 100);
  assert.equal(plan.duplicates.length, 1);
  assert.deepEqual(plan.fresh, []);
});

test('same name with two different mbids are two different artists', () => {
  const existing = [artist(1)];
  const homonym = { ...artist(1), id: 'other-mbid', mbid: 'other-mbid' };
  const plan = planImport(existing, [homonym], 100);
  assert.deepEqual(plan.duplicates, []);
  assert.equal(plan.fresh.length, 1);
});

test('an artist repeated inside one import is kept once', () => {
  const plan = planImport([], [artist(1), artist(1)], 100);
  assert.deepEqual(names(plan.fresh), ['Band 1']);
});

// --- parseLinks: one setlist link per stage, pasted together ---

const link = (n) => `https://www.setlist.fm/setlist/band-${n}/2025/stage-${n}-0000000${n}.html`;

test('parseLinks splits on new lines, spaces and commas, keeping order', () => {
  const text = `${link(1)}\n  ${link(2)} ${link(3)},${link(4)}\r\n`;
  assert.deepEqual(parseLinks(text, 10), { links: [link(1), link(2), link(3), link(4)], rest: [] });
});

test('parseLinks drops blanks and repeated links', () => {
  assert.deepEqual(parseLinks(`\n\n${link(1)}\n${link(1)}\n \n`, 10), { links: [link(1)], rest: [] });
});

test('parseLinks keeps the first max links and returns the rest for later', () => {
  const text = [1, 2, 3, 4].map(link).join('\n');
  assert.deepEqual(parseLinks(text, 2), { links: [link(1), link(2)], rest: [link(3), link(4)] });
});

test('parseLinks on empty input gives nothing to import', () => {
  assert.deepEqual(parseLinks('   \n ', 10), { links: [], rest: [] });
});

// --- ArtistStore.applyImport ---

function storeWith(artists) {
  const store = new ArtistStore();
  store.applyImport(artists);
  let events = 0;
  store.addEventListener('change', () => { events++; });
  return { store, events: () => events };
}

test('applyImport adds and replaces origins in a single change event', () => {
  const { store, events } = storeWith([artist(1, { festival: fest('aaaa') }), artist(2)]);
  const added = store.applyImport([artist(3)], new Map([['mbid-1', fest('bbbb')]]));
  assert.equal(added, 1);
  assert.equal(events(), 1);
  assert.deepEqual(names(store.artists), ['Band 1', 'Band 2', 'Band 3']);
  assert.equal(store.artists[0].festival.setlist_id, 'bbbb');
});

test('applyImport never creates a second entry for the same artist', () => {
  const { store } = storeWith([artist(1)]);
  assert.equal(store.applyImport([artist(1), artist(2), artist(2)]), 1);
  assert.deepEqual(names(store.artists), ['Band 1', 'Band 2']);
});

test('applyImport with nothing to do emits no change event', () => {
  const { store, events } = storeWith([artist(1)]);
  store.applyImport([], new Map());
  assert.equal(events(), 0);
});
