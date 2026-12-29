/* ── Iris Gallery module ────────────────────────────────────────────────────
   The library as one continuous timeline: batches load as the page scrolls,
   and days flow side by side so a day with one photo does not take a row. */

import { escapeHtml, fetchRecords, getPersonMedia, mediaUrl, searchFace, searchFaceByFace, searchFaceByRecord, searchImage, searchMeaning, searchRandom, searchSimilar, searchText, searchWords, warmSearchModel } from './api.js?v=76';
import { onTypingPause } from './typing_pause.js?v=1';
import { chosenCollectionIds, filterParams, initGalleryFilters, onFiltersChanged } from './gallery_filters.js?v=14';
import { openDetail } from './detail.js?v=38';
const { t, tn } = window.irisI18n;

// ── Module state ──────────────────────────────────────────────────────────
// One batch per request; the server pages, the page scrolls.
const BATCH_SIZE = 120;
const BROWSE_CACHE_TTL_MS = 60_000;
const BROWSE_CACHE_MAX = 16;
const browsePageCache = new Map();
let browseController = null;
let loadedPages = 0;
let totalPages = 1;
let totalItems = 0;
let sortBy = 'data';
let sortAsc = 0;
let searchActive = false;
let loadingMore = false;
// The first batch of a new listing is on its way: there is no next one yet.
let loadingFirst = false;
// Bumped whenever what the grid shows is replaced, so a late batch of the
// previous listing is dropped instead of appended to the new one.
let browseToken = 0;

/* Selection state is managed by app.js — gallery just renders checkboxes. */
(window.__irisSelection = window.__irisSelection || new Map());

// ── Filter helpers ──────────────────────────────────────────────────────

// The filter bar (kind, period, person, place, source, album) plus the
// sidebar's album and concept checkboxes.
function getFilterParams() {
  const checked = [...document.querySelectorAll('.collection-filter:checked')].map(cb => cb.value);
  const collections = [...new Set([...checked, ...chosenCollectionIds()])].join(',');
  const concepts = [...document.querySelectorAll('.concept-filter:checked')].map(cb => cb.value).join(',');
  return { ...filterParams(), collection_ids: collections, concept_ids: concepts };
}

// A filter changed: redo the search on screen, or switch gallery filter view.
function refilter() {
  const query = document.getElementById('gallery-search')?.value.trim();
  if (query) runGalleryTextSearch(query);
  else invalidateCache({ keepFilterCache: true });
}

// ── Initialization ────────────────────────────────────────────────────────

export function initGallery() {
  sortBy = document.getElementById('gallery-sort').value;
  sortAsc = document.getElementById('gallery-sort-asc').checked ? 1 : 0;

  document.getElementById('gallery-sort').onchange = () => { sortBy = document.getElementById('gallery-sort').value; invalidateCache(); };
  document.getElementById('gallery-sort-asc').onchange = () => { sortAsc = document.getElementById('gallery-sort-asc').checked ? 1 : 0; invalidateCache(); };
  document.getElementById('gallery-new-media').onclick = () => {
    document.getElementById('gallery-new-media').hidden = true;
    window.scrollTo({ top: 0, behavior: 'smooth' });
    loadFirst();
  };
  observeSentinel();
  initGalleryFilters();
  initSearchModes();
  if (!window.__irisFiltersBound) {
    window.__irisFiltersBound = true;
    onFiltersChanged(refilter);
  }
  const searchInput = document.getElementById('gallery-search');
  const imageInput = document.getElementById('gallery-image-search');
  const clearButton = document.getElementById('gallery-clear-search');
  if (searchInput.dataset.initialized !== 'true') {
    searchInput.dataset.initialized = 'true';
    // Sent when the user pauses typing (their own rhythm), or at once on Enter.
    onTypingPause(searchInput, (value) => {
      const query = value.trim();
      if (query) runGalleryTextSearch(query);
      else if (searchActive) clearGallerySearch();
    });
    warmSearchOnFocus(searchInput);
    imageInput.addEventListener('change', () => {
      const file = imageInput.files[0];
      imageInput.value = '';
      if (file) runGalleryImageSearch(file);
    });
    const faceInput = document.getElementById('gallery-face-search');
    if (faceInput) {
      faceInput.addEventListener('change', () => {
        const file = faceInput.files[0];
        faceInput.value = '';
        if (file) runGalleryFaceSearch(file);
      });
    }
    clearButton.addEventListener('click', clearGallerySearch);
    document.getElementById('gallery-context-clear').addEventListener('click', clearGallerySearch);
    document.getElementById('gallery-random').addEventListener('click', () => {
      runGalleryRandom(parseInt(document.getElementById('search-topk')?.value) || 50);
    });
    const advancedBtn = document.getElementById('gallery-search-advanced');
    advancedBtn.addEventListener('click', () => {
      const panel = document.getElementById('gallery-group-controls');
      const open = panel.hidden;
      panel.hidden = !open;
      advancedBtn.setAttribute('aria-expanded', String(open));
    });

    // Drag an image onto the search bar — skips the native file dialog entirely.
    const hero = document.querySelector('.gallery-search-hero');
    ['dragover', 'dragenter'].forEach(ev => hero.addEventListener(ev, (e) => {
      e.preventDefault();
      hero.classList.add('drag-over');
    }));
    ['dragleave', 'drop'].forEach(ev => hero.addEventListener(ev, (e) => {
      e.preventDefault();
      hero.classList.remove('drag-over');
    }));
    hero.addEventListener('drop', (e) => {
      const file = [...(e.dataTransfer?.files || [])].find(f => f.type.startsWith('image/'));
      if (file) runGalleryImageSearch(file);
    });

    // Paste an image from the clipboard (Ctrl+V) while the gallery is open.
    document.addEventListener('paste', (e) => {
      if (!document.getElementById('tab-gallery').classList.contains('active')) return;
      const item = [...(e.clipboardData?.items || [])].find(i => i.type.startsWith('image/'));
      const file = item?.getAsFile();
      if (file) runGalleryImageSearch(file);
    });
  }

  if (!searchActive && !loadedPages) loadFirst();
  else if (!searchActive) loadMoreIfSentinelVisible();
}

function invalidateCache({ keepFilterCache = false } = {}) {
  if (!keepFilterCache) browsePageCache.clear();
  resetGallerySearchState();
  const visible = document.getElementById('tab-gallery')?.classList.contains('active');
  if (!visible) {
    loadedPages = 0;
    totalPages = 1;
    browseToken++;
    return;
  }
  loadFirst();
}

// ── Live updates ─────────────────────────────────────────────────────────

/* Called by app.js when the library changed (a phone synced, say). Near the
   top the newest batch is redrawn in place, without skeletons; further down,
   a notice offers to go back up, so the grid does not shift under the reader. */
export function onLibraryChanged() {
  browsePageCache.clear();
  const visible = document.getElementById('tab-gallery')?.classList.contains('active');
  if (!visible || searchActive) {
    loadedPages = 0;  // the next visit starts fresh
    return;
  }
  if (window.scrollY < 400) loadFirst({ quiet: true });
  else document.getElementById('gallery-new-media')?.removeAttribute('hidden');
}

// ── Loading ──────────────────────────────────────────────────────────────

function browseFilterKey(filters) {
  return JSON.stringify([
    sortBy,
    sortAsc,
    filters.media_type || 'all',
    filters.album || '',
    filters.date_from || '',
    filters.date_to || '',
    filters.location || '',
    filters.source || '',
    filters.person_id || '',
    filters.subject || '',
    filters.collection_ids || '',
    filters.concept_ids || '',
  ]);
}

// One batch of what the gallery shows, through the active filters.
function fetchGalleryPage(page, requestOptions = {}) {
  return fetchRecords(page, BATCH_SIZE, sortBy, sortAsc, getFilterParams(), requestOptions);
}

async function loadFirst({ quiet = false } = {}) {
  const token = ++browseToken;
  browseController?.abort();
  const filters = getFilterParams();
  const cacheKey = browseFilterKey(filters);
  const cached = !quiet ? browsePageCache.get(cacheKey) : null;
  if (cached && Date.now() - cached.at < BROWSE_CACHE_TTL_MS) {
    const data = cached.data;
    loadingFirst = false;
    loadedPages = data.page;
    totalPages = data.total_pages;
    totalItems = data.total;
    renderGrid(data.records);
    updateBrowseInfo();
    loadMoreIfSentinelVisible();
    return;
  }
  const controller = new AbortController();
  browseController = controller;
  // The pages counted so far are of the listing being replaced: going on from
  // them would skip the first pages of the new one.
  loadingFirst = true;
  const grid = document.getElementById('gallery-grid');
  if (!quiet) grid.innerHTML = renderSkeletons(36);
  try {
    const data = await fetchRecords(1, BATCH_SIZE, sortBy, sortAsc, filters, { signal: controller.signal });
    if (token !== browseToken || searchActive) return;
    if (browsePageCache.size >= BROWSE_CACHE_MAX) {
      browsePageCache.delete(browsePageCache.keys().next().value);
    }
    browsePageCache.set(cacheKey, { data, at: Date.now() });
    loadedPages = data.page;
    totalPages = data.total_pages;
    totalItems = data.total;
    renderGrid(data.records);
    updateBrowseInfo();
  } catch (err) {
    if (token !== browseToken || err?.name === 'AbortError') return;
    if (!quiet) loadedPages = 0;
    if (!quiet) grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(t('common.error', { message: err.message }))}</p>`;
  } finally {
    if (token === browseToken) loadingFirst = false;
  }
  loadMoreIfSentinelVisible();
}

async function loadMore() {
  if (searchActive || loadingFirst || loadingMore || !loadedPages || loadedPages >= totalPages) return;
  loadingMore = true;
  const token = browseToken;
  updateBrowseInfo();
  try {
    const data = await fetchGalleryPage(loadedPages + 1);
    if (token !== browseToken || searchActive) return;
    loadedPages = data.page;
    totalPages = data.total_pages;
    totalItems = data.total;
    appendRecords(data.records);
  } catch {
    // The sentinel offers a retry; scrolling there again also retries.
    if (token === browseToken) setSentinel('error');
    return;
  } finally {
    loadingMore = false;
    // This batch held back the next one of the listing that replaced its own.
    if (token !== browseToken) loadMoreIfSentinelVisible();
  }
  updateBrowseInfo();
  loadMoreIfSentinelVisible();
}

let sentinelObserver = null;

function observeSentinel() {
  const sentinel = document.getElementById('gallery-sentinel');
  if (!sentinel || sentinelObserver) return;
  sentinelObserver = new IntersectionObserver((entries) => {
    if (entries.some((entry) => entry.isIntersecting)) loadMore();
  }, { rootMargin: '1500px 0px' });
  sentinelObserver.observe(sentinel);
  sentinel.addEventListener('click', (event) => {
    if (event.target.closest('[data-retry]')) loadMore();
  });
}

// A short first batch on a tall screen leaves the sentinel in view, and an
// observer only fires on a change: keep loading until the screen is full.
function loadMoreIfSentinelVisible() {
  const sentinel = document.getElementById('gallery-sentinel');
  const pane = document.getElementById('tab-gallery');
  // In a hidden tab (display: none), getBoundingClientRect().top is 0, which
  // would cascade through every page in the library while the user is elsewhere.
  if (!sentinel || searchActive || !pane?.classList.contains('active') || sentinel.offsetParent === null) return;
  const rect = sentinel.getBoundingClientRect();
  if (rect.top < window.innerHeight + 1500) loadMore();
}

function setSentinel(state) {
  const sentinel = document.getElementById('gallery-sentinel');
  if (!sentinel) return;
  if (state === 'loading') sentinel.innerHTML = `<span class="gallery-sentinel-text">${t('gallery.loading_more')}</span>`;
  else if (state === 'error') sentinel.innerHTML = `<button type="button" class="btn btn-subtle" data-retry>${t('gallery.load_more_failed')}</button>`;
  else if (state === 'end') sentinel.innerHTML = totalItems > BATCH_SIZE ? `<span class="gallery-sentinel-text">${t('gallery.reached_start')}</span>` : '';
  else sentinel.innerHTML = '';
}

function updateBrowseInfo() {
  document.getElementById('gallery-page-info').textContent =
    tn('common.items', totalItems, { count: totalItems.toLocaleString(window.irisI18n.locale()) });
  if (searchActive) setSentinel('');
  else if (loadingMore) setSentinel('loading');
  else if (loadedPages >= totalPages) setSentinel(sortBy === 'data' && !sortAsc ? 'end' : '');
  else setSentinel('');
}

// ── Render ────────────────────────────────────────────────────────────────

// Records currently rendered in the grid — the detail modal navigates this list.
let currentRecords = [];
// Incremental membership and db_id lookup for currentRecords (avoids O(N^2) Set rebuilds).
let shownIndices = new Set();
let dbIdByIndex = new Map();
// Bumped by every search and by leaving one: an answer that arrives after
// that belongs to nothing on screen.
let searchRun = 0;
let searchController = null;

function resetRecordIndexes(records) {
  shownIndices = new Set();
  dbIdByIndex = new Map();
  for (const r of records) {
    shownIndices.add(r.index);
    if (r.db_id != null) dbIdByIndex.set(r.index, Number(r.db_id));
  }
}

function dbIdForIndex(index, el = null) {
  const known = dbIdByIndex.get(index);
  if (known) return known;
  const raw = el?.dataset?.dbId;
  const parsed = raw ? Number(raw) : 0;
  return parsed > 0 ? parsed : true;
}

// The selection is kept by position, as the cards are, and its value is the
// photo's lasting id. Records drawn anew may have moved: each selected photo
// follows to its new position, and one that is not among them stays selected
// under a key that is no card's, not on whatever took its place.
function moveSelectionTo(records, { redrawn }) {
  const selection = window.__irisSelection;
  if (!selection.size) return;
  const positions = new Map(records.filter((r) => r.db_id != null).map((r) => [Number(r.db_id), r.index]));
  const entries = [...selection];
  selection.clear();
  for (const [key, dbId] of entries) {
    const elsewhere = redrawn && typeof dbId === 'number' ? `db:${dbId}` : key;
    selection.set(positions.get(dbId) ?? elsewhere, dbId);
  }
}

function getCurrentRecords() {
  return currentRecords;
}

function renderGrid(records) {
  const grid = document.getElementById('gallery-grid');
  currentRecords = (records || []).slice();
  resetRecordIndexes(currentRecords);
  moveSelectionTo(currentRecords, { redrawn: true });
  selectionAnchor = null;
  const byDay = groupsByDay();
  grid.classList.toggle('by-day', byDay);
  if (!currentRecords.length) {
    grid.innerHTML = `<div class="empty-state"><span class="empty-state-icon"><svg class="ico" aria-hidden="true"><use href="#i-search"/></svg></span><p>${t('gallery.none_found')}</p><small>${t('gallery.none_found_hint')}</small></div>`;
    return;
  }
  grid.innerHTML = byDay ? renderDayGroups(currentRecords) : currentRecords.map(renderCard).join('');
}

// By date, the grid reads like a photo app's timeline: a heading per day, and
// days flow side by side, so a day with one photo does not take a whole row.
function groupsByDay() {
  return !searchActive && sortBy === 'data';
}

function renderDayGroups(records) {
  const groups = [];
  for (const record of records) {
    const day = dayLabel(record.file_mtime);
    const last = groups[groups.length - 1];
    if (last && last.day === day) last.records.push(record);
    else groups.push({ day, records: [record] });
  }
  return groups.map(({ day, records: items }) => `
    <section class="day-group" data-day="${escapeHtml(day)}">
      <h3 class="grid-day">${escapeHtml(day)}</h3>
      <div class="day-tiles">${items.map(renderCard).join('')}</div>
    </section>`).join('');
}

// The next batch: the same day continues in its group; items already shown
// (the library moved between two batches) are not shown twice.
function appendRecords(records) {
  const grid = document.getElementById('gallery-grid');
  const fresh = [];
  for (const r of records || []) {
    if (shownIndices.has(r.index)) continue;
    shownIndices.add(r.index);
    if (r.db_id != null) dbIdByIndex.set(r.index, Number(r.db_id));
    fresh.push(r);
  }
  if (!fresh.length) return;
  currentRecords.push(...fresh);
  moveSelectionTo(fresh, { redrawn: false });
  if (!groupsByDay()) {
    grid.insertAdjacentHTML('beforeend', fresh.map(renderCard).join(''));
  } else {
    let offset = 0;
    const lastGroup = grid.lastElementChild;
    if (lastGroup?.classList.contains('day-group')) {
      const sameDay = [];
      const targetDay = lastGroup.dataset.day;
      while (offset < fresh.length && dayLabel(fresh[offset].file_mtime) === targetDay) {
        sameDay.push(fresh[offset++]);
      }
      if (sameDay.length) {
        lastGroup.querySelector('.day-tiles').insertAdjacentHTML('beforeend', sameDay.map(renderCard).join(''));
      }
    }
    if (offset < fresh.length) {
      grid.insertAdjacentHTML('beforeend', renderDayGroups(offset ? fresh.slice(offset) : fresh));
    }
  }
}

// "Today", "Yesterday", "9 October", "9 October 2024" or "No date", in the interface language.
export function dayLabel(epochSeconds, now = new Date()) {
  if (!epochSeconds) return t('gallery.no_date');
  const date = new Date(epochSeconds * 1000);
  const startOf = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const days = Math.round((startOf(now) - startOf(date)) / 86400000);
  if (days === 0) return t('gallery.today');
  if (days === 1) return t('gallery.yesterday');
  const options = { day: 'numeric', month: 'long' };
  if (date.getFullYear() !== now.getFullYear()) options.year = 'numeric';
  return date.toLocaleDateString(window.irisI18n.locale(), options);
}

// A tile, as in a phone gallery: the picture opens the viewer. Selection and
// the shortcuts to similar photos and to this person show on hover or focus.
function renderCard(record) {
  const sel = window.__irisSelection.has(record.index) ? 'checked' : '';
  const thumb = record.thumbnail_url || '';
  const name = escapeHtml(record.arquivo || '');
  const isVideo = record.media_type === 'video';
  const isAudio = record.media_type === 'audio';
  const score = record.score != null
    ? `<span class="score-badge">${Number(record.score).toFixed(3)}</span>`
    : '';
  const picture = thumb
    ? `<img src="${thumb}" loading="lazy" alt="${name}" data-open-detail="${record.index}">`
    : `<button class="tile-missing" type="button" data-action="detail" data-index="${record.index}"
         aria-label="${t('common.open_named', { name })}"><svg class="ico ico-em" aria-hidden="true"><use href="#i-${isVideo ? 'video' : isAudio ? 'music' : 'photos'}"/></svg></button>`;
  // An audio has no picture to compare; without the server's AI these
  // shortcuts are hidden by CSS (see applyCapabilities), as cards may render
  // before the capabilities arrive.
  const similarAction = !isAudio
    ? `<button class="tile-action" type="button" data-action="similar" data-index="${record.index}"
                title="${t('gallery.similar')}" aria-label="${t('gallery.similar_to', { name })}">≈</button>`
    : '';
  const faceAction = !isAudio
    ? `<button class="tile-action" type="button" data-action="face" data-index="${record.index}"
                title="${t('gallery.with_person')}" aria-label="${t('gallery.with_person_of', { name })}"><svg class="ico" aria-hidden="true"><use href="#i-face"/></svg></button>`
    : '';
  const video = isVideo
    ? `<button class="play-overlay" type="button" data-index="${record.index}" aria-label="${t('gallery.play', { name })}">▶</button>`
    : '';

  const dbIdAttr = record.db_id != null ? ` data-db-id="${record.db_id}"` : '';
  return `<div class="media-card" data-index="${record.index}"${dbIdAttr} title="${name}">
    <div class="media-card-img" id="card-img-${record.index}">
      ${picture}
      ${video}
      ${score}
      <input type="checkbox" class="media-checkbox" id="sel_${record.index}" data-index="${record.index}"${dbIdAttr}
             aria-label="${t('common.select_named', { name })}" ${sel}>
      <div class="tile-actions">
        ${similarAction}${faceAction}
      </div>
    </div>
  </div>`;
}
// ── Search modes ────────────────────────────────────────────────────────
// What a typed search looks at. Quick, the default, reads words and needs no
// model; Complete blends the signals; the others keep one of them. The
// model-free ones work with the search model off.
const SEARCH_MODES = [
  { value: 'quick', label: 'search.mode_quick', hint: 'search.mode_quick_hint', model: false },
  { value: 'hybrid', label: 'search.mode_all', hint: 'search.mode_all_hint', model: true },
  { value: 'visual', label: 'search.mode_scene', hint: 'search.mode_scene_hint', model: true },
  { value: 'description', label: 'search.mode_description', hint: 'search.mode_description_hint', model: true },
  { value: 'written', label: 'search.mode_written', hint: 'search.mode_written_hint', model: false },
];
// Fewer results than this from a word search, and the photo search is offered.
const FEW_WORD_RESULTS = 12;
// At most this many photos close in meaning below the ones found by words.
const MAX_CLOSE_IN_MEANING = 24;
// Upper limit accepted by the search endpoints when the user asks for more results.
const MAX_SEARCH_TOP_K = 500;
const SEARCH_TOP_K_STEPS = [50, 150, 300, MAX_SEARCH_TOP_K];

function nextSearchTopK(current) {
  return SEARCH_TOP_K_STEPS.find((step) => step > current) || MAX_SEARCH_TOP_K;
}

function formatSearchCount(total, requestedTopK) {
  return total >= requestedTopK && requestedTopK < MAX_SEARCH_TOP_K
    ? t('gallery.results_more', { count: total })
    : tn('gallery.results', total);
}

function appendSearchLoadMore(total, requestedTopK, onLoadMore) {
  const grid = document.getElementById('gallery-grid');
  grid.querySelector('.search-load-more-row')?.remove();
  if (total < requestedTopK || requestedTopK >= MAX_SEARCH_TOP_K) return;
  const nextTopK = nextSearchTopK(requestedTopK);
  const row = document.createElement('div');
  row.className = 'search-load-more-row';
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.id = 'gallery-load-more-search';
  btn.className = 'btn btn-subtle';
  btn.textContent = t('gallery.load_more_search');
  btn.addEventListener('click', () => {
    btn.disabled = true;
    onLoadMore(nextTopK);
  });
  row.appendChild(btn);
  grid.appendChild(row);
}
const SEARCH_MODE_KEY = 'iris.searchMode';

// ── Loading the model ahead of the search ────────────────────────────────
// Focusing the box starts loading the model a search by content needs, so the
// first search does not wait for it. Once per search: focusing again before a
// search by content was made asks nothing more.
let warmArmed = true;

function modeUsesModel(mode) {
  if (mode === 'description' && synonymsReady()) return false;  // a small model of its own
  return Boolean(SEARCH_MODES.find((item) => item.value === mode)?.model);
}

function warmSearchModelOnce() {
  if (!warmArmed || window.__irisCapabilities?.semantic_search === false) return;
  const saved = localStorage.getItem(SEARCH_MODE_KEY);
  const mode = SEARCH_MODES.some((item) => item.value === saved) ? saved : currentSearchMode();
  if (!modeUsesModel(mode)) return;
  warmArmed = false;
  warmSearchModel();  // 204 (off, loaded) or a failure: asked again after the next search
}

export function warmSearchOnFocus(input) {
  if (!input || input.dataset.warmBound === 'true') return;
  input.dataset.warmBound = 'true';
  input.addEventListener('focus', warmSearchModelOnce);
}

function currentSearchMode() {
  return document.getElementById('search-mode')?.value || 'quick';
}

// The annotations by meaning (a small model of their own) are ready to search.
function synonymsReady() {
  return window.__irisCapabilities?.annotation_synonyms === true;
}

function modeAvailable(mode) {
  if (window.__irisCapabilities?.semantic_search !== false) return true;
  if (mode === 'description' && synonymsReady()) return true;
  return !SEARCH_MODES.find((item) => item.value === mode)?.model;
}

function renderSearchModes() {
  const box = document.getElementById('search-modes-options');
  if (!box) return;
  let mode = currentSearchMode();
  if (!SEARCH_MODES.some((item) => item.value === mode) || !modeAvailable(mode)) mode = 'quick';
  document.getElementById('search-mode').value = mode;
  box.innerHTML = SEARCH_MODES.map((item) => {
    const off = !modeAvailable(item.value);
    const active = item.value === mode;
    const tip = off ? `${t(item.hint)} ${t('search.mode_needs_model')}` : t(item.hint);
    return `<button type="button" class="search-mode${active ? ' active' : ''}" data-search-mode="${item.value}"
      aria-pressed="${active}" aria-description="${escapeHtml(tip)}" data-tip="${escapeHtml(tip)}"${off ? ' aria-disabled="true"' : ''}>${escapeHtml(t(item.label))}</button>`;
  }).join('');
  const current = SEARCH_MODES.find((item) => item.value === mode);
  document.getElementById('search-modes-hint').textContent = current ? t(current.hint) : '';
}

function initSearchModes() {
  const box = document.getElementById('search-modes-options');
  if (!box || box.dataset.initialized === 'true') return;
  box.dataset.initialized = 'true';
  const saved = localStorage.getItem(SEARCH_MODE_KEY);
  if (saved && SEARCH_MODES.some((item) => item.value === saved)) document.getElementById('search-mode').value = saved;
  box.addEventListener('click', (event) => {
    const button = event.target.closest('[data-search-mode]');
    if (!button || button.getAttribute('aria-disabled') === 'true') return;
    document.getElementById('search-mode').value = button.dataset.searchMode;
    localStorage.setItem(SEARCH_MODE_KEY, button.dataset.searchMode);
    renderSearchModes();
    const query = document.getElementById('gallery-search')?.value.trim();
    if (query) runGalleryTextSearch(query);
  });
  // "Search also by what the photo shows": this search once, in Complete.
  document.getElementById('gallery-context-label')?.addEventListener('click', (event) => {
    if (!event.target.closest('[data-search-photo]')) return;
    const query = document.getElementById('gallery-search')?.value.trim();
    if (query) runGalleryTextSearch(query, 'hybrid');
  });
  // The pill scrolls sideways on a phone, which would clip a tooltip drawn
  // inside it: one floating box, placed under the button it explains.
  const tip = document.createElement('div');
  tip.className = 'search-mode-tip';
  tip.setAttribute('role', 'tooltip');
  tip.hidden = true;
  document.body.appendChild(tip);
  const show = (event) => {
    const button = event.target.closest?.('[data-tip]');
    if (!button) return;
    tip.textContent = button.dataset.tip;
    tip.hidden = false;
    const box = button.getBoundingClientRect();
    const left = Math.min(Math.max(8, box.left + box.width / 2 - tip.offsetWidth / 2), window.innerWidth - tip.offsetWidth - 8);
    tip.style.left = `${left}px`;
    tip.style.top = `${box.bottom + 8}px`;
  };
  const hide = () => { tip.hidden = true; };
  box.addEventListener('pointerover', show);
  box.addEventListener('focusin', show);
  box.addEventListener('pointerleave', hide);
  box.addEventListener('focusout', hide);
  box.addEventListener('click', hide);
  window.addEventListener('scroll', hide, { passive: true });
  renderSearchModes();
}

function gallerySearchOptions(mode = currentSearchMode()) {
  let balance = 0.5;
  let text_bonus = 2.0;
  let lexical_weight = 0.25;
  if (mode === 'description') {
    // The annotations' meaning only: words written on the image stay out.
    balance = 0.0;
    text_bonus = 0.0;
    lexical_weight = 0.0;
  } else if (mode === 'visual') {
    balance = 1.0;
    text_bonus = 0.0;
    lexical_weight = 0.0;
  } else if (mode === 'custom') {
    balance = parseFloat(document.getElementById('search-balance').value);
    text_bonus = parseFloat(document.getElementById('search-textbonus').value);
    lexical_weight = parseFloat(document.getElementById('search-lexical').value);
  }
  const filters = getFilterParams();
  return {
    top_k: parseInt(document.getElementById('search-topk').value) || 50,
    threshold: parseFloat(document.getElementById('search-threshold').value),
    balance,
    text_bonus,
    lexical_weight,
    translate: document.getElementById('search-translate').checked,
    media_type: filters.media_type,
    collection_ids: filters.collection_ids,
    concept_ids: filters.concept_ids,
    date_from: filters.date_from,
    date_to: filters.date_to,
    location: filters.location,
    source: filters.source,
    person_id: filters.person_id,
    subject: filters.subject,
    album: filters.album,
  };
}

async function runGalleryTextSearch(query, modeOverride = '', topKOverride = null) {
  const { run, signal } = enterSearchMode();
  const grid = document.getElementById('gallery-grid');
  if (!topKOverride) {
    grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.searching')}</p>`;
  }
  try {
    const semanticSearch = window.__irisCapabilities?.semantic_search !== false;
    let mode = modeOverride || currentSearchMode();
    if (!modeAvailable(mode)) mode = 'quick';
    const options = gallerySearchOptions(mode);
    if (topKOverride) options.top_k = Math.min(topKOverride, MAX_SEARCH_TOP_K);
    const requestedTopK = options.top_k;
    const words = mode === 'quick' || mode === 'written';
    let data;
    if (words) data = await searchWords(query, mode === 'written' ? 'written' : 'all', options, { signal });
    else if (mode === 'description' && synonymsReady()) data = await searchMeaning(query, false, options, { signal });
    else {
      data = await searchText(query, options, { signal });
      warmArmed = true;  // the model may be let go after this one: the next focus asks again
    }
    if (run !== searchRun) return;
    const countLabel = formatSearchCount(data.total, requestedTopK);
    document.getElementById('gallery-page-info').textContent = countLabel;
    const modeLabel = SEARCH_MODES.find((item) => item.value === mode)?.label;
    const kind = modeLabel ? `${t('gallery.search')} · ${t(modeLabel)}` : t('gallery.search');
    // An English-only model got the query untranslated: say so, results suffer.
    const untranslated = data.untranslated ? ` · <span class="search-untranslated">${escapeHtml(t('gallery.untranslated'))}</span>` : '';
    const offerPhoto = mode === 'quick' && semanticSearch && data.total < FEW_WORD_RESULTS
      ? ` <button type="button" class="btn-link search-photo-offer" data-search-photo>${escapeHtml(t('search.search_photo_too'))}</button>`
      : '';
    setGalleryContext(`${kind}: <strong>${escapeHtml(query)}</strong> · ${countLabel}${untranslated}${offerPhoto}`);
    renderGrid(data.results);
    appendSearchLoadMore(data.results.length, requestedTopK, (nextTopK) => {
      runGalleryTextSearch(query, modeOverride, nextTopK);
    });
    if (mode === 'quick' && synonymsReady()) await addCloseInMeaning(query, options, run, signal);
  } catch (error) {
    if (run !== searchRun || error?.name === 'AbortError') return;
    grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

// Below the photos found by words, the ones whose annotation means about the
// same ("smiling face" for "smiley"). Asked after the words are on screen, so
// they never wait for it; a failure here leaves the word search as it is.
async function addCloseInMeaning(query, options, run, signal) {
  let data;
  try {
    data = await searchMeaning(query, true, options, { signal });
  } catch {
    return;
  }
  if (run !== searchRun) return;
  const shown = new Set(currentRecords.map((record) => record.index));
  const close = data.results.filter((record) => !shown.has(record.index)).slice(0, MAX_CLOSE_IN_MEANING);
  if (!close.length) return;
  const grid = document.getElementById('gallery-grid');
  if (!currentRecords.length) grid.innerHTML = '';
  grid.insertAdjacentHTML('beforeend', `<h3 class="grid-also">${escapeHtml(t('search.also_close'))}
    <small>${escapeHtml(t('search.also_close_hint'))}</small></h3>`);
  appendRecords(close);
}

async function runGalleryImageSearch(file, topKOverride = null) {
  const { run, signal } = enterSearchMode();
  const grid = document.getElementById('gallery-grid');
  if (!topKOverride) {
    grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.searching_image')}</p>`;
  }
  try {
    const baseOpts = gallerySearchOptions();
    if (topKOverride) baseOpts.top_k = Math.min(topKOverride, MAX_SEARCH_TOP_K);
    const requestedTopK = baseOpts.top_k;
    const opts = {
      ...baseOpts,
      group_results: document.getElementById('image-group-enabled').checked,
      group_mode: document.getElementById('image-group-mode')?.value || 'balanced',
      show_singletons: true,
    };
    const data = await searchImage(file, opts, { signal });
    if (run !== searchRun) return;
    const countLabel = formatSearchCount(data.total, requestedTopK);
    document.getElementById('gallery-page-info').textContent = countLabel;
    setGalleryContext(`${t('gallery.image_search')} · ${countLabel}`);
    if (Array.isArray(data.groups)) renderGroupedGrid(data.groups);
    else renderGrid(data.results);
    appendSearchLoadMore(data.results.length, requestedTopK, (nextTopK) => {
      runGalleryImageSearch(file, nextTopK);
    });
  } catch (error) {
    if (run !== searchRun || error?.name === 'AbortError') return;
    grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

// Busca por pessoa: detecta o rosto da foto enviada e traz mídias com aquela pessoa.
export async function runGalleryFaceSearch(file) {
  const { run, signal } = enterSearchMode();
  const grid = document.getElementById('gallery-grid');
  grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.finding_person')}</p>`;
  try {
    const data = await searchFace(file, { top_k: parseInt(document.getElementById('search-topk')?.value) || 50 }, { signal });
    if (run !== searchRun) return;
    document.getElementById('gallery-page-info').textContent = tn('gallery.with_that_person', data.total);
    setGalleryContext(`${t('gallery.person_of_upload')} · ${tn('common.media', data.total)}`);
    renderGrid(data.results);
  } catch (error) {
    if (run !== searchRun || error?.name === 'AbortError') return;
    const friendly = /422/.test(error.message)
      ? t('gallery.no_face_upload')
      : t('common.error', { message: error.message });
    grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(friendly)}</p>`;
  }
}

// Busca por pessoa usando um item JÁ na galeria como referência (rosto mais forte).
export async function runGalleryFaceByRecord(index, dbId) {
  const { run, signal } = enterSearchMode();
  const grid = document.getElementById('gallery-grid');
  grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.finding_person_library')}</p>`;
  try {
    const data = await searchFaceByRecord(index, { db_id: dbId || '', top_k: parseInt(document.getElementById('search-topk')?.value) || 50 }, { signal });
    if (run !== searchRun) return;
    document.getElementById('gallery-page-info').textContent = tn('gallery.with_that_person', data.total);
    setGalleryContext(`${t('gallery.person_of_media')} · ${tn('common.items', data.total)}`);
    renderGrid(data.results);
  } catch (error) {
    if (run !== searchRun || error?.name === 'AbortError') return;
    const friendly = /422/.test(error.message)
      ? t('gallery.no_face_media')
      : t('common.error', { message: error.message });
    grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(friendly)}</p>`;
  }
}

// Busca por pessoa a partir de um rosto específico (chip no painel de detalhe).
export async function runGalleryFaceByFace(faceId) {
  const { run, signal } = enterSearchMode();
  const grid = document.getElementById('gallery-grid');
  grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.finding_that_person')}</p>`;
  try {
    const data = await searchFaceByFace(faceId, { top_k: parseInt(document.getElementById('search-topk')?.value) || 50 }, { signal });
    if (run !== searchRun) return;
    document.getElementById('gallery-page-info').textContent = tn('gallery.with_that_person', data.total);
    setGalleryContext(`${t('gallery.selected_face')} · ${tn('common.items', data.total)}`);
    renderGrid(data.results);
  } catch (error) {
    if (run !== searchRun || error?.name === 'AbortError') return;
    grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

// Navega todas as mídias de uma pessoa (clusters da aba Pessoas / rosto no detalhe).
export async function runGalleryPerson(personId) {
  const { run, signal } = enterSearchMode();
  const grid = document.getElementById('gallery-grid');
  grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.loading_person')}</p>`;
  try {
    const data = await getPersonMedia(personId, { signal });
    if (run !== searchRun) return;
    setPersonView({ id: personId, name: data.person_name || '' });
    document.getElementById('gallery-page-info').textContent = tn('gallery.of_that_person', data.total);
    setGalleryContext(`${t('gallery.person')}: <strong>${escapeHtml(data.person_name || t('persons.unnamed'))}</strong> · ${tn('common.media', data.total)}`);
    renderGrid(data.results);
  } catch (error) {
    if (run !== searchRun || error?.name === 'AbortError') return;
    grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

// Renders a similar / random query into the gallery grid. Sets searchActive
// synchronously so a concurrent switchTab → initGallery won't trigger a page load.
// Two answers: a quick one from the regions of the library nearest the item,
// then the exact one, which only reorders what is below the screen -- the
// items already in view never move.
export async function runGallerySimilar(index, dbId) {
  const { run, signal } = enterSearchMode();
  const grid = document.getElementById('gallery-grid');
  grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.finding_similar')}</p>`;
  // By its lasting id: the position names another photo once one has left.
  const options = { ...gallerySearchOptions(), db_id: dbId || '' };
  try {
    const first = await searchSimilar(index, { ...options, stage: 'first' }, { signal });
    if (run !== searchRun) return;
    renderGrid(first.results);
    showSimilarCount();
    const exact = await searchSimilar(index, options, { signal });
    if (run !== searchRun) return;
    mergeBelowScreen(exact.results);
    showSimilarCount();
  } catch (error) {
    if (run !== searchRun || error?.name === 'AbortError') return;
    grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

function showSimilarCount() {
  const total = currentRecords.length;
  document.getElementById('gallery-page-info').textContent = tn('gallery.similar_count', total);
  setGalleryContext(`${t('duplicates.similar')} · ${tn('common.items', total)}`);
}

// Keeps the cards whose top is on screen (or above it) where they are and
// lays out ``results`` after them, without repeating any.
function mergeBelowScreen(results) {
  const grid = document.getElementById('gallery-grid');
  const cards = [...grid.querySelectorAll('.media-card')];
  if (!cards.length || grid.offsetParent === null) {
    renderGrid(results);  // nothing in view to keep
    return;
  }
  let kept = 0;
  while (kept < cards.length && cards[kept].getBoundingClientRect().top < window.innerHeight) kept++;
  const shown = currentRecords.slice(0, kept);
  const seen = new Set(shown.map((record) => record.index));
  const rest = (results || []).filter((record) => !seen.has(record.index));
  for (const card of cards.slice(kept)) card.remove();
  currentRecords = shown.concat(rest);
  resetRecordIndexes(currentRecords);
  grid.insertAdjacentHTML('beforeend', rest.map(renderCard).join(''));
}

export async function runGalleryRandom(n = 50) {
  const { run, signal } = enterSearchMode();
  const grid = document.getElementById('gallery-grid');
  grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.loading_random')}</p>`;
  try {
    const data = await searchRandom(n, { signal });
    if (run !== searchRun) return;
    document.getElementById('gallery-page-info').textContent = tn('gallery.random_count', data.total);
    setGalleryContext(`${t('gallery.random')} · ${tn('common.items', data.total)}`);
    renderGrid(data.results);
  } catch (error) {
    if (run !== searchRun || error?.name === 'AbortError') return;
    grid.innerHTML = `<p style="color:var(--accent);padding:20px;">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

function renderGroupedGrid(groups) {
  const grid = document.getElementById('gallery-grid');
  grid.classList.remove('by-day');
  const clusters = groups.filter((group) => group.length > 1);
  const standalone = groups.filter((group) => group.length === 1).flat();
  const ordered = clusters.flat().concat(standalone);
  currentRecords = ordered;
  resetRecordIndexes(currentRecords);
  if (!ordered.length) {
    grid.innerHTML = `<p style="color:var(--text-muted);padding:20px;">${t('gallery.no_groups')}</p>`;
    return;
  }
  if (!clusters.length) {
    renderGrid(standalone);
    return;
  }
  const sections = clusters.map((group, i) => `
    <section class="search-result-group">
      <div class="search-result-group-title">${t('gallery.group', { n: i + 1 })} · ${tn('common.items', group.length)}</div>
      <div class="media-grid">${group.map(renderCard).join('')}</div>
    </section>
  `);
  if (standalone.length) {
    sections.push(`
      <section class="search-result-group">
        <div class="search-result-group-title">${escapeHtml(t('gallery.other_results'))} · ${tn('common.items', standalone.length)}</div>
        <div class="media-grid">${standalone.map(renderCard).join('')}</div>
      </section>
    `);
  }
  grid.innerHTML = sections.join('');
}

function clearGallerySearch() {
  resetGallerySearchState();
  loadFirst();
}

// Controls that only make sense while browsing the paginated library. A search
// result is a flat top-k list, so during a search these are disabled — otherwise
// a stray click (next page / per-page / sort) silently wipes out the results.
const BROWSE_CONTROL_IDS = ['gallery-sort', 'gallery-sort-asc'];

function setBrowseControlsDisabled(disabled) {
  for (const id of BROWSE_CONTROL_IDS) {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  }
}

function enterSearchMode() {
  searchRun++;
  if (searchController) searchController.abort();
  searchController = new AbortController();
  searchActive = true;
  setPersonView(null);
  browseToken++;  // a batch still in flight belongs to the listing, not the results
  setSentinel('');
  document.getElementById('gallery-clear-search').hidden = false;
  setBrowseControlsDisabled(true);
  return { run: searchRun, signal: searchController.signal };
}

// Context bar: tells the user WHAT the grid is currently showing (search
// results, a person's media, similars…) and offers a one-click way back.
function setGalleryContext(html) {
  const bar = document.getElementById('gallery-context');
  const label = document.getElementById('gallery-context-label');
  if (!bar || !label) return;
  label.innerHTML = html;
  bar.hidden = false;
}

function clearGalleryContext() {
  const bar = document.getElementById('gallery-context');
  if (bar) bar.hidden = true;
  setPersonView(null);
}

// The person whose media the grid shows, so the selection can say "not this person".
function setPersonView(person) {
  window.__irisPersonView = person;
  window.dispatchEvent(new CustomEvent('iris:person-view', { detail: person }));
}

function resetGallerySearchState() {
  searchRun++;
  if (searchController) { searchController.abort(); searchController = null; }
  searchActive = false;
  document.getElementById('gallery-search').value = '';
  document.getElementById('gallery-image-search').value = '';
  document.getElementById('gallery-clear-search').hidden = true;
  clearGalleryContext();
  setBrowseControlsDisabled(false);
}

function renderSkeletons(n) {
  let html = '';
  for (let i = 0; i < n; i++) {
    html += `<div class="skeleton" style="aspect-ratio:1;"></div>`;
  }
  return html;
}

// ── Event delegation (video play, similar, detail, checkbox) ──────────────

function dbIdAt(index) {
  return currentRecords.find((r) => r.index === index)?.db_id;
}

function openDetailAt(index) {
  const pos = currentRecords.findIndex((r) => r.index === index);
  if (pos >= 0) openDetail(currentRecords, pos);
  else openDetail([{ index }], 0);
}

// ── Selection ─────────────────────────────────────────────────────────────

// Where the last selection click landed, for Shift+click ranges.
let selectionAnchor = null;

function setSelected(index, on) {
  const box = document.getElementById(`sel_${index}`);
  if (on) window.__irisSelection.set(index, dbIdForIndex(index, box));
  else window.__irisSelection.delete(index);
  if (box) box.checked = on;
}

/* A click that selects: Shift extends from the previous click to this one,
   in the order the grid shows; otherwise the item toggles. */
function selectFromClick(index, shiftKey, on = !window.__irisSelection.has(index)) {
  const pos = currentRecords.findIndex((r) => r.index === index);
  const anchor = currentRecords.findIndex((r) => r.index === selectionAnchor);
  if (shiftKey && pos >= 0 && anchor >= 0) {
    const [from, to] = pos < anchor ? [pos, anchor] : [anchor, pos];
    for (let i = from; i <= to; i++) setSelected(currentRecords[i].index, true);
  } else {
    setSelected(index, on);
  }
  selectionAnchor = index;
  window.dispatchEvent(new CustomEvent('iris:selection-changed'));
}

function gallerySelectionActive() {
  return window.__irisSelection.size > 0
    && document.getElementById('tab-gallery')?.classList.contains('active');
}

document.addEventListener('click', (e) => {
  const box = e.target.closest('input.media-checkbox');
  if (box && box.closest('#gallery-grid')) {
    selectFromClick(parseInt(box.dataset.index, 10), e.shiftKey, box.checked);
    return;
  }

  // Clicking the card image opens the viewer; while choosing photos (or with
  // Ctrl/⌘), it selects instead, as photo apps do.
  const img = e.target.closest('img[data-open-detail]');
  if (img) {
    e.preventDefault();
    const index = parseInt(img.dataset.openDetail, 10);
    if (gallerySelectionActive() || e.ctrlKey || e.metaKey || e.shiftKey) selectFromClick(index, e.shiftKey);
    else openDetailAt(index);
    return;
  }

  // Person chip on a card → browse all media of that person.
  const chip = e.target.closest('[data-person-chip]');
  if (chip) {
    window.dispatchEvent(new CustomEvent('iris:person', { detail: { personId: parseInt(chip.dataset.personChip) } }));
    return;
  }

  const btn = e.target.closest('button');
  if (!btn) return;

  const index = parseInt(btn.dataset.index);
  if (isNaN(index)) return;

  // ▶ Video: open the detail modal, which plays it in the stage
  if (btn.classList.contains('play-overlay')) {
    openDetailAt(index);
    return;
  }

  // Similar search
  if (btn.dataset.action === 'similar') {
    window.dispatchEvent(new CustomEvent('iris:similar', { detail: { index, db_id: dbIdAt(index) } }));
    return;
  }

  // Search by person from this gallery item
  if (btn.dataset.action === 'face') {
    runGalleryFaceByRecord(index, dbIdAt(index));
    return;
  }

  // Detail modal
  if (btn.dataset.action === 'detail') {
    openDetailAt(index);
    return;
  }

  // Selection checkbox
  if (btn.classList.contains('media-checkbox')) {
    const idx = parseInt(btn.dataset.index);
    if (btn.checked) window.__irisSelection.set(idx, dbIdForIndex(idx, btn));
    else window.__irisSelection.delete(idx);
    window.dispatchEvent(new CustomEvent('iris:selection-changed'));
  }
});

// Checkbox change listener
document.addEventListener('change', (e) => {
  if (!e.target.matches('.media-checkbox')) return;
  const idx = parseInt(e.target.dataset.index);
  if (isNaN(idx)) return;
  if (e.target.checked) window.__irisSelection.set(idx, dbIdForIndex(idx, e.target));
  else window.__irisSelection.delete(idx);
  window.dispatchEvent(new CustomEvent('iris:selection-changed'));
});

// ── Keyboard ──────────────────────────────────────────────────────────────
// Esc lets go of the selection; Delete sends it to the trash (the same
// button, so it still asks first).
document.addEventListener('keydown', (e) => {
  if (!gallerySelectionActive()) return;
  if (document.body.classList.contains('detail-open') || document.querySelector('.app-modal')) return;
  if (e.target.matches('input:not(.media-checkbox), textarea, select, [contenteditable="true"]')) return;
  if (e.key === 'Escape') {
    e.preventDefault();
    for (const index of [...window.__irisSelection.keys()]) setSelected(index, false);
    selectionAnchor = null;
    window.dispatchEvent(new CustomEvent('iris:selection-changed'));
  } else if (e.key === 'Delete') {
    e.preventDefault();
    document.getElementById('btn-trash-selected')?.click();
  }
});

// ── Export for app.js ─────────────────────────────────────────────────────

export { renderGrid, invalidateCache, getCurrentRecords };
