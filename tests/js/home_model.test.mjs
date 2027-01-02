// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Home's model (js/home_model.js) and scope names (js/view_scope.js): a
// /api/home reply (tests/js/fixtures/home_payload*.json, PLAN §2.2) → the rows
// both shells draw, the greeting, the resume card, Start here's candidates
// and what ▶ queues.
// Run: node --test tests/js/home_model.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import {
  buildPage, rowView, itemView, playPlan, openPlan, resumeState, pickStart, greeting, greetingWord,
  subline, fillLines, moreLink, onlineHint, mixTitle, monthDay, homeUrl, agoText, clock, ROW_IDS, dayName,
  newHomeNotice, NEW_HOME_NOTICE,
} from '../../soniqboom/frontend/js/home_model.js';
import {
  SCOPES, scopeQuery, withScope, scopeLabel, shuffleLabel, defaultScope, switchShown, normScope,
} from '../../soniqboom/frontend/js/view_scope.js';
import { pianoOffered, voicesKind } from '../../soniqboom/frontend/js/ti_tabs.js';
import { TRACKER_FORMAT_NAMES } from '../../soniqboom/frontend/js/utils.js';

const here = dirname(fileURLToPath(import.meta.url));
const fixture = (n) => JSON.parse(readFileSync(resolve(here, 'fixtures', n), 'utf8'));
const FULL = fixture('home_payload.json');
const NEW = fixture('home_payload_new_account.json');
const preds = {
  pianoOffered,
  voicesOffered: (t) => !!voicesKind(t),
  patternOffered: (t) => TRACKER_FORMAT_NAMES.has(t.format),
};
const at = (h, m = 0) => new Date(2026, 11, 21, h, m);
const ctx = (o = {}) => ({ shell: 'desktop', now: at(9), user: { username: 'ada' }, isAdmin: true, preds, ...o });

// ── the fixtures are the contract (PLAN §2.2) ──

test('fixture: every row id and item kind of §2.2, with each kind\'s fields', () => {
  const rows = FULL.rows.map(r => r.id);
  assert.deepEqual(rows, ['continue', 'start', 'radio', 'rediscover', 'added_mine', 'new_online', 'most_played', 'top_rated']);
  assert.deepEqual(rows, ROW_IDS);
  for (const k of ['v', 'scope', 'scopes', 'day', 'added_week', 'plays', 'warming', 'rows', 'empty', 'notices']) {
    assert.ok(k in FULL && k in NEW, `top-level ${k}`);
  }
  const FIELDS = {
    track: ['track', 'badge', 'note'],
    album: ['album', 'album_artist', 'artist', 'count', 'track_id', 'format'],
    folder: ['path', 'name', 'count', 'track_id'],
    composer: ['name', 'count', 'track_id'],
    mix: ['key', 'q', 'total', 'names'],
    stream: ['station'],
    tile: ['id', 'total', 'play', 'names', 'date', 'open'],
    start: ['id'],
  };
  const seen = new Set();
  const tileIds = new Set(), startIds = new Set();
  for (const r of [...FULL.rows, ...NEW.rows]) {
    for (const it of r.items) {
      seen.add(it.k);
      for (const f of FIELDS[it.k]) assert.ok(f in it, `${r.id}/${it.k} lacks ${f}`);
      if (it.k === 'tile') tileIds.add(it.id);
      if (it.k === 'start') startIds.add(it.id);
      if (it.k === 'track') assert.ok(it.track.id != null && 'format' in it.track && 'duration' in it.track);
    }
  }
  assert.deepEqual([...seen].sort(), Object.keys(FIELDS).sort());
  assert.deepEqual([...tileIds].sort(), ['forgotten', 'more_by', 'on_this_day', 'winners_unplayed']);
  assert.deepEqual([...startIds].sort(), ['add_music', 'own', 'pattern', 'piano', 'scene_radio', 'voices', 'winners']);
  assert.ok(FULL.rows.find(r => r.id === 'new_online').hint);
});

// ── greeting, subline ──

test('greeting: 04:59 / 05:00 / 11:59 / 12:00 / 17:59 / 18:00', () => {
  assert.equal(greetingWord(at(4, 59)), 'Good evening');
  assert.equal(greetingWord(at(5, 0)), 'Good morning');
  assert.equal(greetingWord(at(11, 59)), 'Good morning');
  assert.equal(greetingWord(at(12, 0)), 'Good afternoon');
  assert.equal(greetingWord(at(17, 59)), 'Good afternoon');
  assert.equal(greetingWord(at(18, 0)), 'Good evening');
  assert.equal(greeting(at(9), { display_name: 'Ada L.', username: 'ada' }), 'Good morning, Ada L.');
  assert.equal(greeting(at(9), { display_name: '  ', username: 'ada' }), 'Good morning, ada');
  assert.equal(greeting(at(20), null), 'Good evening');
});

test('subline, month-day, first URL', () => {
  assert.equal(subline(FULL), '535,718 tunes \u00b7 25 added this week');
  assert.equal(subline({ ...FULL, scope: 'mine' }), '87,883 tunes \u00b7 25 added this week');
  assert.equal(subline(NEW), '447,835 tunes');
  assert.equal(subline({ scope: 'all', scopes: { all: 1 } }), '1 tune');
  assert.equal(monthDay(at(9)), '12-21');
  assert.equal(monthDay(new Date(2026, 0, 5)), '01-05');
  // the boot prefetch asks for exactly this (no scope, no n)
  assert.equal(homeUrl(at(9)), '/api/home?date=12-21');
  assert.equal(homeUrl(at(9), { scope: 'online', n: 10 }), '/api/home?scope=online&date=12-21&n=10');
  assert.equal(dayName('12-21'), '21 December');
  assert.equal(dayName('bad'), '');
});

// ── rows ──

test('buildPage: rows in the reply\'s order, each with words; links named after their view', () => {
  const page = buildPage(FULL, ctx());
  assert.deepEqual(page.rows.map(r => r.id), FULL.rows.map(r => r.id));
  const by = Object.fromEntries(page.rows.map(r => [r.id, r]));
  assert.equal(by.continue.title, 'Continue where you left off');
  assert.equal(by.continue.more.label, 'History');
  assert.equal(by.most_played.more.label, 'Most Played');
  assert.equal(by.top_rated.more.label, 'Top Rated');
  assert.equal(by.radio.more.label, 'Stations');
  assert.equal(by.added_mine.more.label, 'See all');
  assert.equal(by.added_mine.more.q, 'source:local,share added:<7d');
  assert.equal(by.new_online.hint, 'Modland this week \u00b7 989 tunes');
  assert.equal(by.start.hide, true);
  assert.equal(by.radio.hide, false);
  assert.equal(page.greeting, 'Good morning, ada');
  assert.equal(page.scope, 'all');
  assert.equal(page.scopeSwitch.shown, true);
  assert.deepEqual(page.scopeSwitch.keys.map(k => [k.scope, k.label, k.checked]),
                   [['mine', 'My music', false], ['online', 'Online collections', false], ['all', 'Everything', true]]);
  assert.deepEqual(page.lead.map(l => l.label), ['Shuffle everything', 'Search']);
  assert.deepEqual(page.lead[0].src.shuffle, { url: '/api/tracks/shuffled', params: {} });
  assert.equal(page.lead[0].src.total, 535718);
  // the "My music" scope: its own lead key and query
  const mine = buildPage({ ...FULL, scope: 'mine' }, ctx());
  assert.deepEqual([mine.scope, mine.lead[0].label, mine.lead[0].src.shuffle.params.q, mine.lead[0].src.total],
                   ['mine', 'Shuffle my music', 'source:local,share', 87883]);
  assert.deepEqual(page.fills, []);
  assert.equal(page.warming, false);
  // the phone's words and keys
  const ph = buildPage(FULL, ctx({ shell: 'phone' }));
  assert.equal(ph.rows[0].title, 'Recent');
  assert.equal(ph.rows.find(r => r.id === 'new_online').title, 'New online');
  assert.deepEqual(ph.lead.map(l => l.id), ['shuffle']);
});

test('buildPage: rows left out — unknown ids, empty rows, nothing drawable, Start here hidden', () => {
  const p = structuredClone(FULL);
  p.rows.push({ id: 'from_the_future', items: [{ k: 'track', track: { id: 1 } }] });
  p.rows.find(r => r.id === 'top_rated').items = [];
  p.rows.find(r => r.id === 'rediscover').items = [{ k: 'tile', id: 'forgotten', total: 0, play: { ids: [] } }];
  p.rows.find(r => r.id === 'radio').items.unshift({ k: 'hologram' });
  const page = buildPage(p, ctx());
  const ids = page.rows.map(r => r.id);
  assert.ok(!ids.includes('from_the_future'));
  assert.ok(!ids.includes('top_rated'));
  assert.ok(!ids.includes('rediscover'));          // its only tile had nothing in it
  assert.equal(page.rows.find(r => r.id === 'radio').items.length, 6);   // the unknown kind skipped
  assert.ok(!buildPage(FULL, ctx({ startHidden: true })).rows.some(r => r.id === 'start'));
  // no Start-here tile can be drawn (no predicates, not admin, no station/query) → no row
  const s = structuredClone(FULL);
  s.rows.find(r => r.id === 'start').items = [{ k: 'start', id: 'piano', candidates: [] }, { k: 'start', id: 'add_music' }];
  assert.ok(!buildPage(s, ctx({ isAdmin: false })).rows.some(r => r.id === 'start'));
});

test('empty lines from ``empty`` (new account), notices, warming', () => {
  const page = buildPage(NEW, ctx());
  assert.deepEqual(page.rows.map(r => r.id), ['start', 'radio', 'new_online']);
  assert.deepEqual(page.fills, [
    'Continue fills with what you play.',
    'Most played and Top rated fill as you listen and rate.',
    'Rediscover brings back favourites you haven\u2019t heard for six months.',
  ]);
  assert.deepEqual(fillLines(['most_played']), ['Most played fills as you listen.']);
  assert.deepEqual(fillLines(['top_rated']), ['Top rated fills as you rate tunes.']);
  assert.deepEqual(fillLines(null), []);
  // one kind of source only: no switch, the scope is Everything
  assert.equal(page.scopeSwitch.shown, false);
  assert.equal(page.scope, 'all');
  assert.equal(page.lead[0].label, 'Shuffle everything');
  assert.deepEqual(page.lead[0].src.shuffle.params, {});
  // add_music: admins see it, others don't
  // add_music: said once — the Start-here tile already says it
  assert.ok(page.rows[0].items.some(v => v.startId === 'add_music'));
  assert.deepEqual(page.notices, []);
  assert.deepEqual(buildPage(NEW, ctx({ startHidden: true })).notices.map(n => n.id), ['add_music']);
  assert.deepEqual(buildPage(NEW, ctx({ isAdmin: false })).notices, []);
  // an empty library
  const empty = { v: 1, scope: 'all', scopes: { mine: 0, online: 0, all: 0 }, rows: [], empty: [], notices: [{ id: 'add_music', admin: true }] };
  assert.deepEqual(buildPage(empty, ctx({ isAdmin: false })).notices.map(n => [n.title, n.text]),
                   [['No music yet', 'Ask the administrator to add a music folder.']]);
  assert.deepEqual(buildPage(empty, ctx()).notices.map(n => n.id), ['add_music']);
  assert.deepEqual(buildPage(empty, ctx()).lead.map(l => l.id), ['search']);   // nothing to shuffle
  assert.equal(buildPage({ ...NEW, warming: true }, ctx()).warming, true);
  // a broken reply draws the frame, nothing else
  const bad = buildPage(null, ctx());
  assert.deepEqual(bad.rows, []);
});

test('"See all" card only when the view holds more than the shelf (the server\'s has_more) and there is a link', () => {
  const p = structuredClone(FULL);
  const r = p.rows.find(x => x.id === 'new_online');
  assert.equal(rowView(r, ctx()).seeAll, false);
  // exactly n cards and no has_more: the shelf is the whole list (F3)
  r.items = Array.from({ length: 12 }, (_, i) => ({ k: 'track', track: { id: `n${i}`, title: `T${i}`, format: 'SID' }, badge: 'hvsc', note: null }));
  assert.equal(rowView(r, ctx()).seeAll, false);
  assert.equal(rowView(r, ctx({ shell: 'phone' })).seeAll, false);
  // the server read one past n: more there
  r.has_more = true;
  assert.equal(rowView(r, ctx()).seeAll, true);
  assert.equal(rowView(r, ctx({ shell: 'phone' })).seeAll, true);
  assert.equal(rowView({ ...r, has_more: 'yes' }, ctx()).seeAll, false);   // (only a real true)
  delete r.more;
  assert.equal(rowView(r, ctx()).seeAll, false);
  // the fixture's Most played says it
  assert.equal(rowView(FULL.rows.find(x => x.id === 'most_played'), ctx()).seeAll, true);
  assert.equal(rowView(FULL.rows.find(x => x.id === 'top_rated'), ctx()).seeAll, false);
});

test('placeholder names ("<?>", "?", "Unknown" …) name nobody in Home\'s words (F4)', () => {
  const start = (artist, composer = '') => itemView({ k: 'start', id: 'pattern',
    candidates: [{ id: 'z', title: 'SX-64 Demo', artist, composer, format: 'FastTracker 2' }] }, ctx()).sub;
  assert.equal(start('<?>'), 'SX-64 Demo, row by row, like the tracker.');
  assert.equal(start(' ? '), 'SX-64 Demo, row by row, like the tracker.');
  assert.equal(start('Unknown Artist'), 'SX-64 Demo, row by row, like the tracker.');
  assert.equal(start('<?>', 'Jeroen Tel'), 'SX-64 Demo by Jeroen Tel, row by row, like the tracker.');   // the next field
  assert.equal(start('!!!'), 'SX-64 Demo by !!!, row by row, like the tracker.');                     // a real act
  const tr = itemView({ k: 'track', track: { id: 'a', title: 'T', artist: '<?>', format: 'SID' }, badge: null, note: null }, ctx());
  assert.equal(tr.sub, 'SID');
  assert.equal(tr.label, 'T, SID \u2014 play');
  const r = resumeState({ cuedTrack: { id: 'a', title: 'T', artist: '???', format: 'SID', duration: 10 }, cuedSec: 2 });
  assert.equal(r.sub, 'SID');
});

test('D9 notice: per shell — Appearance on the desktop, Library on the phone', () => {
  assert.equal(newHomeNotice('desktop'), 'Home is the new start page. Prefer your last view? Settings \u203a Appearance \u203a Open on.');
  assert.equal(newHomeNotice('phone'), 'Home is the new start page. Prefer your last list? Settings \u203a Library \u203a Open on.');
  assert.equal(newHomeNotice(), newHomeNotice('desktop'));
  assert.equal(NEW_HOME_NOTICE, newHomeNotice('desktop'));
});

test('moreLink / onlineHint / mixTitle', () => {
  assert.equal(moreLink(null), null);
  assert.equal(moreLink({ view: 'smart', key: 'nope' }), null);
  assert.equal(moreLink({ view: 'search' }), null);
  assert.equal(moreLink({ view: 'galaxy' }), null);
  assert.equal(onlineHint({ collection: 'HVSC', count: 1, days: 30 }), 'HVSC in 30 days \u00b7 1 tune');
  assert.equal(onlineHint({ collection: 'HVSC', count: 0, days: 7 }), '');
  assert.equal(mixTitle('chip:sid'), 'C64 Radio');
  assert.equal(mixTitle('chip:paula'), 'Amiga Radio');
  assert.equal(mixTitle('chip:spc700,2a03,gameboy,huc6280,ym2612'), 'Console Radio');
  // every group core/home.py MIX_GROUPS builds has a name of its own
  for (const k of ['chip:sid', 'chip:paula', 'chip:spc700,2a03,gameboy,huc6280,ym2612', 'chip:ym2149', 'chip:ay', 'chip:opl', 'chip:pokey']) {
    assert.notEqual(mixTitle(k), 'Radio', k);
  }
  assert.equal(mixTitle('chip:ay'), 'ZX Spectrum Radio');
  assert.equal(mixTitle('chip:pokey'), 'Atari 8-bit Radio');
  assert.equal(mixTitle('chip:zzz'), 'Radio');
});

// ── cards ──

test('itemView: every kind of the fixture is drawn with a full accessible name', () => {
  const page = buildPage(FULL, ctx());
  for (const r of page.rows) {
    for (const v of r.items) {
      assert.ok(v.key && v.title && v.label, `${r.id}/${v.k}`);
      assert.ok(v.main === 'play' || v.main === 'open');
    }
  }
  const by = Object.fromEntries(page.rows.map(r => [r.id, r]));
  const corps = by.new_online.items[0];
  assert.equal(corps.label, 'Corpsicle, #?, ProTracker, Modland \u2014 play');
  assert.equal(corps.badge, 'Modland');
  assert.equal(corps.coverId, 't-mod-1');
  assert.equal(corps.trackId, 't-mod-1');
  const rob = by.continue.items.find(v => v.k === 'composer');
  assert.equal(rob.label, 'Rob Hubbard, composer, 96 tunes \u2014 open');
  assert.equal(rob.main, 'open');
  assert.equal(by.radio.items[0].title, 'C64 Radio');
  assert.equal(by.radio.items[0].sub, '64,631 tunes, shuffled');
  assert.equal(by.radio.items[0].kicker, 'Rob Hubbard, Martin Galway, Ben Daglish \u2026');
  assert.equal(by.radio.items[3].live, true);
  assert.equal(by.radio.items[3].sub, 'C64 \u00b7 live');
  // only track, album and folder cards can be dragged onto a playlist / the queue
  const drag = Object.fromEntries(page.rows.flatMap(r => r.items).map(v => [v.k, !!v.draggable]));
  assert.deepEqual(drag, { album: true, composer: false, folder: true, start: false, mix: false, stream: false, tile: false, track: true });
  assert.equal(by.radio.items[3].coverId, null);
  assert.deepEqual(by.most_played.items.map(v => v.note), ['9 plays', '5 plays', '2 plays']);
  assert.deepEqual(by.top_rated.items.map(v => v.note), ['\u2605\u2605\u2605\u2605\u2605', '\u2605\u2605\u2605\u2605']);
  const tiles = by.rediscover.items;
  assert.deepEqual(tiles.map(t => t.kicker), ['On this day', 'Compo winners', 'Forgotten favourites', 'More by composers you play']);
  assert.equal(tiles[0].title, '21 December');
  assert.equal(tiles[3].title, 'Matt Gray, Rob Hubbard');
  assert.equal(itemView({ k: 'album', album: '' }), null);
  assert.equal(itemView({ k: 'mix', key: 'chip:sid', q: 'chip:sid', total: 0 }), null);
});

// ── Start here ──

test('Start here: a tile plays the first candidate its rule accepts (pianoOffered true / false)', () => {
  const piano = FULL.rows[1].items[0];
  // the first candidate is a ProTracker module (no Piano tab), the second a SID
  assert.equal(pianoOffered(piano.candidates[0]), false);
  assert.equal(pickStart(piano, preds).track.id, 't-sid-1');
  assert.equal(pickStart(piano, { pianoOffered: () => false }), null);
  assert.equal(pickStart(piano, {}), null);                     // no rule handed in: no tile
  // ti_tabs.js's voicesKind as is (the plan's wording) works as the Voices rule
  assert.equal(pickStart(FULL.rows[1].items[1], { voicesKind }).track.id, 't-xm-1');
  // the pattern rule has a default here: a tracker module
  assert.equal(pickStart(FULL.rows[1].items[2], {}).track.id, 't-mod-2');
  // a non-classic tune names its composer
  assert.equal(itemView(FULL.rows[1].items[2], ctx()).sub, 'Space Debris, row by row, like the tracker.');
  assert.equal(itemView({ k: 'start', id: 'pattern', candidates: [{ id: 'z', title: 'Zeta', artist: 'Ann', format: 'FastTracker 2' }] }, ctx()).sub,
               'Zeta by Ann, row by row, like the tracker.');
  // a winners / own tile with an empty query is not drawn (it would shuffle everything)
  assert.equal(pickStart({ k: 'start', id: 'own', q: ' ', total: 5 }, preds), null);
  const voices = FULL.rows[1].items[1];                         // FLAC first: no mixer
  assert.equal(pickStart(voices, preds).track.id, 't-xm-1');
  const v = itemView(piano, ctx());
  assert.equal(v.title, 'Watch a SID play');
  assert.equal(v.sub, 'Monty on the Run on a piano roll, note by note.');   // a named classic: the tune alone (§3.6)
  assert.equal(v.tag, 'PIANO');
  assert.equal(itemView(voices, ctx()).sub, 'Strobe by Purple Motion: mute a voice, hear another alone.');
  const page = buildPage(FULL, ctx());
  assert.deepEqual(page.rows[1].items.map(i => i.startId), ['piano', 'voices', 'pattern', 'scene_radio', 'winners', 'own', 'add_music']);
  // not an admin: no "Add your music"
  assert.ok(!buildPage(FULL, ctx({ isAdmin: false })).rows[1].items.some(i => i.startId === 'add_music'));
  // the phone promises only Now Playing (D5): no Piano / Solo / Pattern words, no voices tile
  const ph = buildPage(FULL, ctx({ shell: 'phone' })).rows[1].items;
  assert.deepEqual(ph.map(i => i.startId), ['piano', 'pattern', 'scene_radio', 'winners', 'own', 'add_music']);
  for (const i of ph) assert.doesNotMatch(`${i.title} ${i.sub} ${i.tag}`, /piano|solo|pattern/i);
  assert.equal(ph[0].title, 'Hear a SID, voice by voice');
  assert.equal(ph[1].title, 'An Amiga module');                 // ProTracker
  const xm = { k: 'start', id: 'pattern', candidates: [{ id: 'x', title: 'Strobe', format: 'FastTracker 2' }] };
  assert.equal(itemView(xm, ctx({ shell: 'phone' })).title, 'A tracker module');
});

test('Start here plans: play then open the right Track Info tab (desktop) / Now Playing (phone)', () => {
  const row = FULL.rows[1];
  assert.deepEqual(playPlan(row, 0, ctx()), { do: 'start', start: 'piano', tab: 'piano', track: row.items[0].candidates[1] });
  assert.equal(playPlan(row, 1, ctx()).tab, 'voices');
  assert.equal(playPlan(row, 2, ctx()).tab, 'info');
  assert.equal(playPlan(row, 0, ctx({ shell: 'phone' })).tab, 'now-playing');
  assert.equal(playPlan(row, 3, ctx()).station.sid, 'scene:slayradio');
  assert.deepEqual(playPlan(row, 4, ctx()).src.shuffle.params, { q: 'place:1' });
  assert.equal(playPlan(row, 4, ctx()).src.total, 806);
  assert.deepEqual(playPlan(row, 6, ctx()), { do: 'start', start: 'add_music' });
  assert.deepEqual(playPlan(row, 0, { preds: {} }), { do: 'none' });
});

// ── what ▶ queues ──

test('playPlan: what ▶ queues (PLAN §2.2)', () => {
  const R = Object.fromEntries(FULL.rows.map(r => [r.id, r]));
  // new_online: the row's search as a source, from this card on
  const n = playPlan(R.new_online, 1, ctx());
  assert.equal(n.do, 'source');
  assert.equal(n.offset, 1);
  assert.equal(n.explicit, true);
  assert.deepEqual(n.src.ordered, { url: '/api/tracks', params: { q: 'source:collection added:<7d', sort: 'added', order: 'desc' } });
  assert.deepEqual(n.src.shuffle, { url: '/api/tracks/shuffled', params: { q: 'source:collection added:<7d' } });
  // without a link (cards older than a year): the shelf itself
  const nl = structuredClone(R.new_online); delete nl.more;
  assert.equal(playPlan(nl, 1, ctx()).do, 'queue');
  // rankings: the shelf's own rows, a plain queue starting at the card
  const m = playPlan(R.most_played, 2, ctx());
  assert.deepEqual([m.do, m.index, m.tracks.map(t => t.id)], ['queue', 2, ['t-mod-2', 't-xm-1', 't-flac-1']]);
  // a shelf mixing kinds: only its track cards make the queue
  const mixed = { id: 'most_played', items: [R.continue.items[0], ...R.most_played.items.slice(0, 2)] };
  const c = playPlan(mixed, 2, ctx());
  assert.deepEqual([c.do, c.index, c.tracks.map(t => t.id)], ['queue', 1, ['t-mod-2', 't-xm-1']]);
  // a card view's own index is the reply's: with the resume card leading, the
  // shelf position (1) and the reply index (0) differ
  const resume = resumeState({ cuedTrack: { id: 'q', title: 'Q', duration: 10 }, cuedSec: 1 });
  const rv = rowView(R.continue, ctx({ resume }));
  assert.equal(rv.items[1].index, 0);
  assert.equal(playPlan(R.continue, rv.items[1], ctx()).do, 'album');
  assert.deepEqual(playPlan(R.continue, rv.items[0], ctx()), { do: 'none' });   // the resume card: resume.action
  assert.deepEqual(playPlan(R.continue, 0, ctx()), { do: 'album', album: 'Final Fantasy Crystal Chronicles', artist: 'Kumi Tanioka', album_artist: 'Kumi Tanioka' });
  assert.deepEqual(playPlan(R.continue, 1, ctx()).src.shuffle, { url: '/api/tracks/shuffled', params: { composer: 'Rob Hubbard' } });
  assert.deepEqual(playPlan(R.continue, 2, ctx()), { do: 'folder', path: '/music/mods' });
  // mixes: a seeded shuffle of q
  const x = playPlan(R.radio, 0, ctx());
  assert.deepEqual([x.do, x.src.shuffle.params.q, x.src.total, x.src.label], ['shuffle', 'chip:sid', 64631, 'C64 Radio']);
  assert.equal(playPlan(R.radio, 4, ctx()).do, 'station');
  // tiles: ids in the order sent, or a shuffle of q
  assert.deepEqual(playPlan(R.rediscover, 0, ctx()).ids, ['t-sid-1', 't-sid-2', 't-mod-1']);
  assert.equal(playPlan(R.rediscover, 1, ctx()).src.shuffle.params.q, 'place:1 plays:0');
  assert.deepEqual(playPlan(R.rediscover, 9, ctx()), { do: 'none' });
});

test('openPlan: albums, folders, composers, mixes, stations, tiles with ``open``', () => {
  const R = Object.fromEntries(FULL.rows.map(r => [r.id, r]));
  assert.deepEqual(openPlan(R.continue.items[0]), { view: 'album', album: 'Final Fantasy Crystal Chronicles', artist: 'Kumi Tanioka', album_artist: 'Kumi Tanioka' });
  assert.deepEqual(openPlan(R.continue.items[1]), { view: 'composer', name: 'Rob Hubbard' });
  assert.deepEqual(openPlan(R.continue.items[2]), { view: 'folder', path: '/music/mods' });
  assert.deepEqual(openPlan(R.radio.items[0]), { view: 'search', q: 'chip:sid' });
  assert.deepEqual(openPlan(R.radio.items[3]), { view: 'stations', tab: 'scene' });
  assert.deepEqual(openPlan(R.rediscover.items[1]), { view: 'search', q: 'place:1 plays:0' });
  assert.equal(openPlan(R.rediscover.items[0]), null);
  assert.equal(openPlan(R.new_online.items[0]), null);
});

// ── resume card ──

test('resumeState: an offer from another device, a queue cued here, neither', () => {
  const now = Date.UTC(2026, 11, 21, 9, 0, 0);
  const track = { id: 't-mod-1', title: 'Corpsicle', artist: '#?', format: 'ProTracker', duration: 259 };
  const offer = resumeState({
    offer: { who: 'Firefox \u00b7 Mac', changed: now / 1000 - 14 * 60, count: 25, index: 1, position: 161, currentId: 't-mod-1' },
    offerTrack: track,
    cuedTrack: { id: 'other', title: 'Ignored' }, cuedSec: 3,
  }, now);
  assert.equal(offer.state, 'offer');
  assert.equal(offer.kicker, 'Paused on Firefox \u00b7 Mac \u00b7 14 min ago');
  assert.equal(offer.title, 'Corpsicle');
  assert.equal(offer.sub, '#? \u00b7 ProTracker');
  assert.equal(offer.timeText, '2:41');
  assert.equal(offer.leftText, '1:38 left');
  assert.equal(offer.valueText, '2:41 of 4:19');
  assert.equal(offer.moreText, 'Queue \u00b7 23 more');
  assert.equal(offer.action, 'resume-offer');
  assert.ok(Math.abs(offer.progress - 161 / 259) < 1e-9);
  // the card's cover is its track's (F2: refreshCovers / art_ready reach it)
  assert.deepEqual([offer.trackId, offer.coverId], ['t-mod-1', 't-mod-1']);
  const bare = resumeState({ offer: { who: 'x', currentId: 't-9', position: 3 } }, now);
  assert.deepEqual([bare.trackId, bare.coverId, bare.title], ['t-9', 't-9', 'Your queue']);
  const cued = resumeState({ offer: null, cuedTrack: track, cuedSec: 30, cuedSavedAt: now - 3 * 3600e3, cuedCount: 1 }, now);
  assert.deepEqual([cued.state, cued.kicker, cued.timeText, cued.moreText, cued.action],
                   ['cued', 'Paused here \u00b7 3 h ago', '0:30', '', 'play-pause']);
  // a cued position past the end (or in the last two seconds) starts from the top; no duration → no bar
  assert.equal(resumeState({ cuedTrack: { ...track }, cuedSec: 999 }, now).timeText, '0:00');
  assert.equal(resumeState({ cuedTrack: { ...track }, cuedSec: 999 }, now).leftText, '4:19 left');
  const nodur = resumeState({ cuedTrack: { id: 1, title: 'x' }, cuedSec: 5 }, now);
  assert.deepEqual([nodur.progress, nodur.leftText, nodur.kicker], [null, '', 'Paused here']);
  assert.equal(resumeState({}, now), null);
  assert.equal(resumeState(null, now), null);
  assert.equal(resumeState({ offer: { who: 'x' } }, now), null);    // an offer with nothing to show
  // the card leads Continue — and makes a Continue row when the reply has none
  const page = buildPage(FULL, ctx({ resume: offer }));
  assert.equal(page.rows[0].items[0].k, 'resume');
  assert.equal(page.rows[0].items.length, FULL.rows[0].items.length + 1);
  const pnew = buildPage(NEW, ctx({ resume: cued }));
  assert.deepEqual([pnew.rows[0].id, pnew.rows[0].items.length], ['continue', 1]);
  // …and the "Continue fills…" line goes, as Continue is drawn
  assert.ok(!pnew.fills.some(l => l.startsWith('Continue')));
});

test('agoText / clock', () => {
  const now = 1_800_000_000_000;
  assert.equal(agoText(now - 10e3, now), 'just now');
  assert.equal(agoText((now - 59 * 60e3) / 1000, now), '59 min ago');
  assert.equal(agoText(now - 25 * 3600e3, now), 'yesterday');
  assert.equal(agoText(now - 4 * 86400e3, now), '4 days ago');
  assert.equal(agoText(null, now), '');
  assert.equal(clock(3723), '1:02:03');
  assert.equal(clock(-1), '0:00');
});

// ── view_scope ──

test('view_scope: queries match core/view_scope.py; withScope; default; switch', () => {
  assert.deepEqual(SCOPES, ['mine', 'online', 'all']);
  assert.equal(scopeQuery('mine'), 'source:local,share');
  assert.equal(scopeQuery('online'), 'source:collection');
  assert.equal(scopeQuery('all'), '');
  assert.equal(scopeQuery('bogus'), '');
  assert.equal(withScope('chip:sid', 'online'), 'source:collection chip:sid');
  assert.equal(withScope('chip:sid', 'all'), 'chip:sid');
  assert.equal(withScope('', 'mine'), 'source:local,share');
  assert.equal(withScope('source:collection added:<7d', 'mine'), 'source:collection added:<7d');
  assert.equal(scopeLabel('online'), 'Online collections');
  assert.equal(shuffleLabel('online'), 'Shuffle the online collections');
  assert.equal(defaultScope('online', { mine: 5 }), 'online');
  assert.equal(defaultScope(null, { mine: 5 }), 'mine');
  assert.equal(defaultScope(null, { mine: 0, online: 9 }), 'all');
  assert.equal(defaultScope('nope', null), 'all');
  assert.equal(switchShown({ mine: 1, online: 1, all: 2 }), true);
  assert.equal(switchShown({ mine: 0, online: 1, all: 1 }), false);
  assert.equal(switchShown({ mine: 3, online: 0, all: 3 }), false);
  assert.equal(normScope('x'), null);
});

test('resumeState: a place at the tune\'s end shows the whole tune left (Resume starts it from the top)', () => {
  const end = resumeState({ offer: { who: 'Chrome on Mac', changed: 0, position: 16, currentId: 'a', count: 1, index: 0 },
                            offerTrack: { id: 'a', title: 'Title Screen', format: 'SPC', duration: 16 } });
  assert.equal(end.position, 0);
  assert.equal(end.progress, 0);
  assert.equal(end.leftText, '0:16 left');
  const mid = resumeState({ cuedTrack: { id: 'a', title: 'T', duration: 16 }, cuedSec: 13.9 });
  assert.equal(mid.position, 13.9);
  assert.match(mid.leftText, /^0:0[23] left$/);
});

// ── UX8 P8: the radio row's own stations, the offline-folders notice, the
// desktop's phone card and "Set up again" ──
import { stationTitle, stationDesc, FOLDERS_OFFLINE, PHONE_CARD, SETUP_AGAIN } from '../../soniqboom/frontend/js/home_model.js';

const LIB_RADIO = { k: 'radio', kind: 'library', key: 'library', label: 'Library Radio', total: 808,
                    names: ['Cadaver', 'Rob Hubbard'], scope: 'all' };
const DEEP = { k: 'radio', kind: 'deep', key: 'deep', label: 'Deep cuts', total: 28, names: ['Rob Hubbard'], scope: 'mine' };

test('P8 radio items: words, accessible name, ▶ starts the radio session, the menu opens My radio', () => {
  const v = itemView(LIB_RADIO, { shell: 'desktop' });
  assert.equal(v.k, 'radio');
  assert.equal(v.key, 'radio:library');
  assert.equal(v.title, 'Library Radio');
  assert.equal(v.sub, '808 tunes, never-ending');
  assert.equal(v.main, 'play');
  assert.match(v.label, /^Library Radio, radio, 808 tunes, never-ending — play$/);
  assert.match(v.kicker, /Cadaver, Rob Hubbard/);
  const d = itemView(DEEP, {});
  assert.equal(d.sub, '28 tunes you haven\u2019t played');
  assert.equal(itemView({ ...DEEP, total: 0 }, {}), null, 'an empty station is not drawn');
  assert.equal(itemView({ ...DEEP, kind: 'platform' }, {}), null, 'only the two own stations');
  const row = { id: 'radio', items: [LIB_RADIO, DEEP] };
  assert.deepEqual(playPlan(row, 0), { do: 'radio', radio: { kind: 'library', key: 'library', scope: 'all', label: 'Library Radio' } });
  assert.deepEqual(playPlan(row, 1).radio, { kind: 'deep', key: 'deep', scope: 'mine', label: 'Deep cuts' });
  assert.deepEqual(openPlan(LIB_RADIO), { view: 'stations', tab: 'mine' });
  assert.equal(stationTitle({ kind: 'deep' }), 'Deep cuts', 'no label: the kind\u2019s title');
  assert.equal(stationDesc({ kind: 'winners' }), null);
});

test('P8 buildPage: the radio row leads with the stations; the phone card and "Set up again" are the desktop\u2019s', () => {
  const p = { scope: 'all', scopes: { all: 808, mine: 808, online: 0 }, phone_card: true,
              rows: [{ id: 'radio', items: [LIB_RADIO, DEEP, { k: 'stream', station: { name: 'Nectarine', url: 'http://x' } }] }] };
  const desk = buildPage(p, { shell: 'desktop', isAdmin: true, now: new Date(2026, 11, 21, 10) });
  const radio = desk.rows.find((r) => r.id === 'radio');
  assert.deepEqual(radio.items.map((c) => c.k), ['radio', 'radio', 'stream']);
  assert.equal(desk.phoneCard, true);
  assert.deepEqual(desk.setupAgain, SETUP_AGAIN);
  const lis = buildPage(p, { shell: 'desktop', isAdmin: false, now: new Date(2026, 11, 21, 10) });
  assert.equal(lis.setupAgain, null, '"Set up again" is an administrator\u2019s');
  assert.equal(buildPage({ ...p, phone_card: false }, { shell: 'desktop' }).phoneCard, false, 'hidden: no card');
  const phone = buildPage(p, { shell: 'phone', isAdmin: true, now: new Date(2026, 11, 21, 10) });
  assert.equal(phone.phoneCard, false);
  assert.equal(phone.setupAgain, null);
  assert.equal(PHONE_CARD.hide, 'Hide');
});

test('P8 buildPage: all music folders offline — its own notice, never "Add your music" / "No music yet"', () => {
  const p = { scope: 'all', scopes: { all: 0, mine: 0, online: 0 }, rows: [],
              notices: [{ id: 'folders_offline', admin: true }] };
  const adm = buildPage(p, { shell: 'desktop', isAdmin: true });
  assert.deepEqual(adm.notices, [{ id: 'folders_offline', ...FOLDERS_OFFLINE, admin: true }]);
  const lis = buildPage({ ...p, notices: [{ id: 'folders_offline', admin: false }] }, { shell: 'phone', isAdmin: false });
  assert.deepEqual(lis.notices.map((n) => [n.id, n.admin]), [['folders_offline', false]], 'no "No music yet" beside it');
  // (the reply's admin flag is not enough on its own: the account must be one)
  assert.equal(buildPage(p, { shell: 'desktop', isAdmin: false }).notices[0].admin, false);
  // no folder at all: the old notices
  const none = buildPage({ ...p, notices: [] }, { shell: 'phone', isAdmin: false });
  assert.deepEqual(none.notices.map((n) => n.id), ['no_music']);
});
