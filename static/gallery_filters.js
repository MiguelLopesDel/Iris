/* ── Gallery filters: the media-type chips, the "Filters" panel, the active chips ──
   The same choices the Android app offers: kind of media, period, person,
   place, source and a smart album. The state lives here; the gallery asks for
   it (filterParams) and is told when it changes (onFiltersChanged). */

import { escapeHtml, fetchSearchFacets, listCollections, listPersons } from './api.js?v=75';
import { openModal } from './ui.js?v=20';
const { t } = window.irisI18n;

const MEDIA_TYPES = [
  ['all', 'filters.type_all'],
  ['image', 'filters.type_photos'],
  ['video', 'filters.type_videos'],
  ['audio', 'filters.type_audio'],
];
// Smart albums and sources share their names with the app's albums.
const ALBUM_LABELS = {
  all: 'filters.album_all', camera: 'filters.album_camera', screenshots: 'filters.album_screenshots',
  videos: 'filters.type_videos', audio: 'filters.type_audio', whatsapp: 'filters.album_whatsapp',
  favorites: 'filters.album_favorites', downloads: 'filters.album_downloads', gifs: 'filters.album_gifs',
};

const EMPTY = {
  mediaType: 'all', album: '', collectionId: 0, collectionName: '',
  dateFrom: '', dateTo: '', location: '', source: '', personId: 0, personName: '', subject: '',
};
let state = { ...EMPTY };
const listeners = [];

export const albumLabel = (key) => (ALBUM_LABELS[key] ? t(ALBUM_LABELS[key]) : key);

/** The query parameters the records and search endpoints take. */
export function filterParams() {
  return {
    media_type: state.mediaType,
    album: state.album,
    date_from: state.dateFrom,
    date_to: state.dateTo,
    location: state.location,
    source: state.source,
    person_id: state.personId || '',
    subject: state.subject,
  };
}

/** The user's own album chosen in the panel, as ids for `collection_ids`. */
export function chosenCollectionIds() {
  return state.collectionId ? [String(state.collectionId)] : [];
}

export function onFiltersChanged(callback) {
  listeners.push(callback);
}

/** Show the gallery through these filters alone, whatever was chosen before. */
export function browseOnly(filters) {
  setFilters({ ...EMPTY, ...filters });
}

/** Replace some of the filters (an album opened from the Albums tab, say). */
export function setFilters(changes) {
  state = { ...state, ...changes };
  render();
  listeners.forEach((callback) => callback());
}

// "Filters" counts what the panel sets, not the media-type chips beside it.
function activeCount() {
  return [state.album || state.collectionId, state.dateFrom || state.dateTo, state.location, state.source, state.personId, state.subject]
    .filter(Boolean).length;
}

// ── Period labels, as the app writes them ─────────────────────────────────

const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

function quickPeriods(years) {
  const today = new Date();
  const periods = [
    [t('filters.this_month'), iso(new Date(today.getFullYear(), today.getMonth(), 1)), iso(today)],
    [t('filters.this_year'), iso(new Date(today.getFullYear(), 0, 1)), iso(today)],
  ];
  years.forEach((y) => periods.push([String(y.year), `${y.year}-01-01`, `${y.year}-12-31`]));
  return periods;
}

function formatDay(value) {
  const [y, m, d] = value.split('-').map(Number);
  return new Date(y, m - 1, d).toLocaleDateString(window.irisI18n.locale(), { dateStyle: 'medium' });
}

function periodLabel(from, to) {
  const match = quickPeriods([]).find(([, f, tEnd]) => f === from && tEnd === to);
  if (match) return match[0];
  if (from && to && from.endsWith('-01-01') && to.endsWith('-12-31') && from.slice(0, 4) === to.slice(0, 4)) {
    return from.slice(0, 4);
  }
  if (from && from === to) return formatDay(from);
  if (from && to) return `${formatDay(from)} – ${formatDay(to)}`;
  if (from) return t('filters.since', { date: formatDay(from) });
  return t('filters.until', { date: formatDay(to) });
}

// ── The bar above the grid ────────────────────────────────────────────────

function render() {
  const bar = document.getElementById('gallery-filterbar');
  if (!bar) return;
  const count = activeCount();
  const chips = [];
  if (state.album) chips.push(['album', `${albumLabel(state.album)}`]);
  if (state.collectionId) chips.push(['collection', state.collectionName]);
  if (state.dateFrom || state.dateTo) chips.push(['period', `${periodLabel(state.dateFrom, state.dateTo)}`]);
  if (state.personId) chips.push(['person', `${state.personName || t('persons.unnamed')}`]);
  if (state.location) chips.push(['location', `⌖ ${state.location}`]);
  if (state.source) chips.push(['source', albumLabel(state.source)]);
  if (state.subject) chips.push(['subject', state.subject]);
  bar.innerHTML = `
    <div class="filter-types" role="group" aria-label="${escapeHtml(t('filters.kind'))}">
      ${MEDIA_TYPES.map(([value, key]) => `<button type="button" class="filter-type${state.mediaType === value ? ' active' : ''}"
        data-media-type="${value}" aria-pressed="${state.mediaType === value}">${escapeHtml(t(key))}</button>`).join('')}
      <button type="button" class="filter-type filter-open${count ? ' active' : ''}" data-open-filters aria-haspopup="dialog">
        ${escapeHtml(t('filters.title'))}${count ? ` <span class="filter-count">${count}</span>` : ''}</button>
    </div>
    ${chips.length ? `<div class="filter-active">${chips.map(([name, label]) => `
      <button type="button" class="filter-active-chip" data-clear-filter="${name}"
        aria-label="${escapeHtml(t('filters.remove', { name: label }))}">${escapeHtml(label)} <span aria-hidden="true">✕</span></button>`).join('')}
      ${chips.length > 1 ? `<button type="button" class="btn-link" data-clear-filter="all">${escapeHtml(t('filters.clear'))}</button>` : ''}
    </div>` : ''}`;
}

const CLEARS = {
  album: { album: '' },
  collection: { collectionId: 0, collectionName: '' },
  period: { dateFrom: '', dateTo: '' },
  person: { personId: 0, personName: '' },
  location: { location: '' },
  source: { source: '' },
  subject: { subject: '' },
  all: {
    album: '', collectionId: 0, collectionName: '', dateFrom: '', dateTo: '',
    location: '', source: '', personId: 0, personName: '', subject: '',
  },
};

// ── The panel ─────────────────────────────────────────────────────────────

const FACETS_TTL_MS = 60_000;
let cachedFacets = null;
let cachedFacetsAt = 0;
let cachedPersons = null;
let cachedPersonsAt = 0;
let facetsInFlight = null;
let personsInFlight = null;
// The user's albums: shown from the last answer at once, refreshed on every
// open, since creating or renaming one does not announce a library change.
let cachedCollections = null;
let collectionsInFlight = null;

function invalidateFilterPanelCache() {
  cachedFacets = null;
  cachedFacetsAt = 0;
  cachedPersons = null;
  cachedPersonsAt = 0;
}

window.addEventListener('iris:library-changed', invalidateFilterPanelCache);

function loadFacets() {
  const now = Date.now();
  if (cachedFacets && now - cachedFacetsAt < FACETS_TTL_MS) return Promise.resolve(cachedFacets);
  if (!facetsInFlight) {
    facetsInFlight = fetchSearchFacets()
      .then((data) => {
        cachedFacets = data || { years: [], locations: [], sources: [] };
        cachedFacetsAt = Date.now();
        return cachedFacets;
      })
      .catch(() => cachedFacets || { years: [], locations: [], sources: [] })
      .finally(() => { facetsInFlight = null; });
  }
  return facetsInFlight;
}

function loadNamedPersons() {
  const now = Date.now();
  if (cachedPersons && now - cachedPersonsAt < FACETS_TTL_MS) return Promise.resolve(cachedPersons);
  if (!personsInFlight) {
    personsInFlight = listPersons({ namedOnly: true })
      .then((data) => {
        cachedPersons = (data.persons || []).filter((p) => p.name);
        cachedPersonsAt = Date.now();
        return cachedPersons;
      })
      .catch(() => cachedPersons || [])
      .finally(() => { personsInFlight = null; });
  }
  return personsInFlight;
}

function loadCollections() {
  if (!collectionsInFlight) {
    collectionsInFlight = listCollections()
      .then((data) => {
        cachedCollections = data.collections || [];
        return cachedCollections;
      })
      .catch(() => cachedCollections || [])
      .finally(() => { collectionsInFlight = null; });
  }
  return collectionsInFlight;
}

function openPanel() {
  const draft = { ...state };
  const body = document.createElement('div');
  body.className = 'filters-panel';

  let facets = cachedFacets || { years: [], locations: [], sources: [] };
  let persons = cachedPersons || [];
  let collections = cachedCollections || [];
  let loadingFacets = !cachedFacets;
  let loadingPersons = !cachedPersons;

  function option(group, value, label, selected) {
    return `<button type="button" class="filter-option${selected ? ' active' : ''}" data-group="${group}"
      data-value="${escapeHtml(String(value))}" aria-pressed="${selected}">${escapeHtml(label)}</button>`;
  }

  function section(title, options) {
    return options ? `<section class="filters-section"><h5>${escapeHtml(title)}</h5><div class="filter-options">${options}</div></section>` : '';
  }

  function draw() {
    const periods = quickPeriods(facets.years || []);
    const custom = (draft.dateFrom || draft.dateTo)
      && !periods.some(([, f, to]) => f === draft.dateFrom && to === draft.dateTo);
    const loadingHint = (loadingFacets || loadingPersons)
      ? `<p class="filter-empty">${escapeHtml(t('common.loading'))}</p>`
      : '';
    body.innerHTML = section(t('filters.period'),
      periods.map(([label, f, to]) => option('period', `${f}|${to}`, label, draft.dateFrom === f && draft.dateTo === to)).join('')
      + option('period', 'custom', custom ? periodLabel(draft.dateFrom, draft.dateTo) : t('filters.choose'), custom))
      + `<div class="filter-range" ${custom || body.dataset.range ? '' : 'hidden'}>
          <label>${escapeHtml(t('filters.from'))} <input type="date" data-range="from" value="${escapeHtml(draft.dateFrom)}"></label>
          <label>${escapeHtml(t('filters.to'))} <input type="date" data-range="to" value="${escapeHtml(draft.dateTo)}"></label>
        </div>`
      + section(t('persons.kicker'), persons.map((p) => option('person', p.id, p.name, draft.personId === p.id)).join(''))
      + section(t('filters.place'), (facets.locations || []).map((l) => option('location', l.label, `${l.label} · ${l.count}`, draft.location === l.label)).join(''))
      + section(t('filters.source'), (facets.sources || []).map((s) => option('source', s.key, `${albumLabel(s.key)} · ${s.count}`, draft.source === s.key)).join(''))
      + section(t('view.collections_title'), Object.keys(ALBUM_LABELS).filter((k) => k !== 'all')
        .map((k) => option('album', k, albumLabel(k), draft.album === k)).join('')
        + collections.map((c) => option('collection', c.id, `${c.name} · ${c.count || 0}`, draft.collectionId === c.id)).join(''))
      + loadingHint;
  }

  body.addEventListener('click', (event) => {
    const button = event.target.closest('[data-group]');
    if (!button) return;
    const { group, value } = button.dataset;
    const on = button.classList.contains('active');
    if (group === 'period') {
      if (value === 'custom') { body.dataset.range = '1'; draw(); return; }
      const [from, to] = value.split('|');
      Object.assign(draft, on ? { dateFrom: '', dateTo: '' } : { dateFrom: from, dateTo: to });
      delete body.dataset.range;
    } else if (group === 'person') {
      const person = persons.find((p) => String(p.id) === value);
      Object.assign(draft, on ? { personId: 0, personName: '' } : { personId: person.id, personName: person.name });
    } else if (group === 'collection') {
      // One album at a time, whether the library made it or the user did.
      const album = collections.find((c) => String(c.id) === value);
      Object.assign(draft, on ? CLEARS.collection : { album: '', collectionId: album.id, collectionName: album.name });
    } else if (group === 'album') {
      Object.assign(draft, CLEARS.collection, { album: on ? '' : value });
    } else {
      draft[group] = on ? '' : value;
    }
    draw();
  });
  body.addEventListener('change', (event) => {
    const input = event.target.closest('[data-range]');
    if (!input) return;
    draft[input.dataset.range === 'from' ? 'dateFrom' : 'dateTo'] = input.value;
  });

  // Render immediately with local choices and any cached facets/persons; remote
  // sections stream in independently without blocking the whole modal.
  draw();
  const modal = openModal({
    kicker: t('view.gallery_title'),
    title: t('filters.title'),
    body,
    actions: [
      { label: t('filters.clear'), onClick: () => { Object.assign(draft, CLEARS.all); draw(); } },
      { label: t('filters.apply'), primary: true, onClick: (close) => { close(); setFilters(draft); } },
    ],
  });

  loadFacets().then((data) => {
    facets = data;
    loadingFacets = false;
    if (body.isConnected) draw();
  });
  loadCollections().then((data) => {
    collections = data;
    if (body.isConnected) draw();
  });
  loadNamedPersons().then((data) => {
    persons = data;
    loadingPersons = false;
    if (body.isConnected) draw();
  });
  return modal;
}

function warmFilterPanel() {
  loadFacets();
  if (!cachedCollections) loadCollections();
  loadNamedPersons();
}

export function initGalleryFilters() {
  const bar = document.getElementById('gallery-filterbar');
  if (!bar || bar.dataset.bound) return;
  bar.dataset.bound = '1';
  bar.addEventListener('pointerover', (event) => {
    if (event.target.closest('[data-open-filters]')) warmFilterPanel();
  });
  bar.addEventListener('focusin', (event) => {
    if (event.target.closest('[data-open-filters]')) warmFilterPanel();
  });
  bar.addEventListener('click', (event) => {
    const type = event.target.closest('[data-media-type]');
    if (type) { setFilters({ mediaType: type.dataset.mediaType }); return; }
    if (event.target.closest('[data-open-filters]')) { openPanel(); return; }
    const clear = event.target.closest('[data-clear-filter]');
    if (clear) setFilters(CLEARS[clear.dataset.clearFilter]);
  });
  render();
}
