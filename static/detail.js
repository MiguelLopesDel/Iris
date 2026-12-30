/* ── Iris Detail modal ──────────────────────────────────────────────────────
   Google-Photos-style viewer: media stage on the left, info aside on the
   right. Navigates the records currently rendered in the gallery (←/→),
   plays video natively, shows curated + full metadata on demand, and lets
   the user assign detected faces to persons. Replaces the old inline
   detail panel and, in the gallery, the image lightbox. */

import {
  addSpaceItem,
  addPersonMedia,
  assignFacePerson,
  rejectFace,
  removePersonMedia,
  escapeHtml,
  faceThumbUrl,
  fetchRecord,
  getRecordFaces,
  getRecordMetadata,
  listCollections,
  listConcepts,
  listPersons,
  renameRecord,
  setAlbumMember,
  setConceptMatch,
  listSpaces,
  mediaUrl,
  redoMyItem,
  searchSimilar,
  setFavorite,
  trashRecords,
} from './api.js?v=76';
import { confirmModal, openModal, promptModal, toast } from './ui.js?v=21';
import { choosePersonToMark, pickPersonModal } from './persons.js?v=26';
const { t, tn } = window.irisI18n;

const modal = document.getElementById('detail-modal');
const stageMedia = document.getElementById('detail-media');
const asideEl = document.getElementById('detail-aside');
const counterEl = document.getElementById('detail-counter');
const prevBtn = document.getElementById('detail-prev');
const nextBtn = document.getElementById('detail-next');
const closeBtn = document.getElementById('detail-close');

const state = {
  records: [],   // entries: gallery records or `{ index }` stubs (merged after fetch)
  pos: -1,
  open: false,
  token: 0,      // guards async renders against fast navigation
  abortController: null,
  preloadTimer: null,
  metadataByPhoto: new Map(),
  similarByPhoto: new Map(),
};

let toggleCatalogCache = null;
let toggleCatalogFetchedAt = 0;
const TOGGLE_CACHE_MS = 30000;

window.addEventListener('iris:library-changed', () => {
  toggleCatalogCache = null;
  state.metadataByPhoto.clear();
  state.similarByPhoto.clear();
});

function cancelPendingDetailWork() {
  if (state.abortController) {
    state.abortController.abort();
    state.abortController = null;
  }
  if (state.preloadTimer) {
    clearTimeout(state.preloadTimer);
    state.preloadTimer = null;
  }
}

// ── Public API ─────────────────────────────────────────────────────────────

export function openDetail(records, pos) {
  if (!modal || !records || !records.length) return;
  state.records = records;
  state.pos = Math.max(0, Math.min(pos, records.length - 1));
  state.open = true;
  state.metadataByPhoto.clear();
  state.similarByPhoto.clear();
  toggleCatalogCache = null;
  modal.hidden = false;
  modal.classList.remove('immersive');
  document.body.classList.add('detail-open');
  render();
}

export function openDetailByIndex(index, dbId) {
  openDetail([dbId ? { index, db_id: dbId } : { index }], 0);
}

function closeDetail() {
  if (!state.open) return;
  state.open = false;
  state.token++;
  cancelPendingDetailWork();
  state.metadataByPhoto.clear();
  teardownVideo();
  modal.hidden = true;
  modal.classList.remove('immersive');
  document.body.classList.remove('detail-open');
}

function nav(delta) {
  const next = state.pos + delta;
  if (next < 0 || next >= state.records.length) return;
  state.pos = next;
  render();
}

// ── Stage ──────────────────────────────────────────────────────────────────

function teardownVideo() {
  const video = stageMedia.querySelector('video, audio');
  if (video) {
    video.pause();
    video.removeAttribute('src');
    video.load();
  }
  stageMedia.innerHTML = '';
}

function samePhoto(a, b) {
  return a.db_id && b.db_id ? a.db_id === b.db_id : a.index === b.index;
}

// What is kept per photo is kept by its lasting id: a position passes to another
// photo when one leaves.
function photoKey(r) {
  return r.db_id ? `id:${r.db_id}` : r.index;
}

function hasFile(r) {
  return r && r.resolved_path && r.resolved_path !== 'None';
}

function canOpenHostFolder() {
  return window.__irisCapabilities?.open_host_folder !== false;
}

function renderStage(r) {
  teardownVideo();
  if (r.media_type === 'video' && hasFile(r)) {
    const video = document.createElement('video');
    video.controls = true;
    video.autoplay = true;
    video.muted = true;   // autoplay is only allowed muted; user unmutes in-player
    video.playsInline = true;
    video.src = mediaUrl(r.resolved_path);
    stageMedia.appendChild(video);
    return;
  }
  if (r.media_type === 'audio' && hasFile(r)) {
    // An audio has no picture: a note and the player, not a broken image.
    const card = document.createElement('div');
    card.className = 'detail-audio';
    const icon = document.createElement('span');
    icon.className = 'detail-audio-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = '♪';
    const name = document.createElement('p');
    name.className = 'detail-audio-name';
    name.textContent = r.arquivo || '';
    const audio = document.createElement('audio');
    audio.controls = true;
    audio.preload = 'metadata';
    audio.src = mediaUrl(r.resolved_path);
    card.append(icon, name, audio);
    stageMedia.appendChild(card);
    return;
  }
  const img = document.createElement('img');
  img.alt = r.arquivo || '';
  const full = hasFile(r) && r.media_type !== 'video' ? mediaUrl(r.resolved_path) : '';
  img.src = full || r.thumbnail_url || '';
  if (full && r.thumbnail_url) {
    // Show the thumbnail instantly while the original streams in.
    img.style.backgroundImage = `url("${r.thumbnail_url}")`;
    img.style.backgroundSize = 'contain';
    img.style.backgroundRepeat = 'no-repeat';
    img.style.backgroundPosition = 'center';
  }
  img.addEventListener('error', () => {
    if (full && img.src !== r.thumbnail_url && r.thumbnail_url) img.src = r.thumbnail_url;
  }, { once: true });
  stageMedia.appendChild(img);
}

function preloadOriginal(r) {
  const img = new Image();
  img.src = mediaUrl(r.resolved_path);
}

function schedulePreloadNeighbors(token) {
  if (state.preloadTimer) clearTimeout(state.preloadTimer);
  state.preloadTimer = setTimeout(() => {
    state.preloadTimer = null;
    if (!state.open || token !== state.token) return;
    for (const delta of [1, -1]) {
      const at = state.pos + delta;
      const r = state.records[at];
      if (!r || r.media_type !== 'image') continue;
      if (hasFile(r)) {
        preloadOriginal(r);
        continue;
      }
      // A list item has no path: ask for the item, keep it for when it opens.
      fetchRecord(r.index, { dbId: r.db_id })
        .then((full) => {
          if (!full || token !== state.token || state.records[at] !== r) return;
          if (r.db_id && full.db_id && full.db_id !== r.db_id) return;
          state.records[at] = Object.assign({}, r, full);
          if (hasFile(full)) preloadOriginal(full);
        })
        .catch(() => {});
    }
  }, 250);
}

// ── Render orchestration ───────────────────────────────────────────────────

function drawPosition() {
  const total = state.records.length;
  counterEl.textContent = total > 1 ? `${state.pos + 1} / ${total}` : '';
  prevBtn.hidden = total <= 1;
  nextBtn.hidden = total <= 1;
  prevBtn.disabled = state.pos <= 0;
  nextBtn.disabled = state.pos >= total - 1;
}

async function render() {
  cancelPendingDetailWork();
  const token = ++state.token;
  const controller = new AbortController();
  state.abortController = controller;
  const { signal } = controller;
  const stub = state.records[state.pos];
  drawPosition();

  if (stub.media_type) renderStage(stub);
  else teardownVideo();
  asideEl.innerHTML = `<div class="detail-loading">${t('common.loading')}</div>`;

  let r;
  try {
    r = await fetchRecord(stub.index, { dbId: stub.db_id, signal }).catch((err) => {
      throw err?.name === 'AbortError' ? err : new Error(t('detail.not_found'));
    });
    // The library changed under the viewer (a photo left on another tab, say):
    // the position now holds another photo, which must not be shown as this one.
    if (stub.db_id && r.db_id && r.db_id !== stub.db_id) {
      throw new Error(t('detail.library_changed'));
    }
  } catch (err) {
    if (token !== state.token || err?.name === 'AbortError') return;
    asideEl.innerHTML = `<div class="detail-loading">${escapeHtml(t('common.error', { message: err.message }))}</div>`;
    return;
  }
  if (token !== state.token) return;

  // Merge so stage/nav can reuse the full record from now on.
  state.records[state.pos] = Object.assign({}, stub, r);
  // A list item has no path (lists do not look for files): the stage showed
  // its thumbnail, and now gets the original.
  if (!stub.media_type || (!hasFile(stub) && hasFile(r))) renderStage(r);
  renderAside(r, token, signal);
  schedulePreloadNeighbors(token);
}

// ── Aside ──────────────────────────────────────────────────────────────────

// Each tag opens the photos that share it.
function subjectChips(tags) {
  const names = [...new Set(tags.split(',').map((tag) => tag.trim()).filter(Boolean))];
  return `<div class="detail-chips">${names.map((name) => `<button class="detail-chip" type="button"
    data-subject="${escapeHtml(name)}" aria-label="${escapeHtml(t('common.open_named', { name }))}">${escapeHtml(name)}</button>`).join('')}</div>`;
}

function section(label, contentHtml, { id = '', open = true } = {}) {
  if (!contentHtml) return '';
  const idAttr = id ? ` id="${id}"` : '';
  if (open) {
    return `<section class="detail-section"${idAttr}><h4>${label}</h4>${contentHtml}</section>`;
  }
  return `<details class="detail-section"${idAttr}><summary>${label}</summary>${contentHtml}</details>`;
}

// "Fri, 9 Oct 2026 · 15:39" in the interface language, as the app titles a photo.
function formatWhen(date) {
  if (!date || Number.isNaN(date.getTime())) return '';
  const day = date.toLocaleDateString(window.irisI18n.locale(), { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
  const time = date.toLocaleTimeString(window.irisI18n.locale(), { hour: '2-digit', minute: '2-digit' });
  return `${day.charAt(0).toUpperCase()}${day.slice(1)} · ${time}`;
}

function renderAside(r, token, signal) {
  const sizeKb = r.file_size != null ? `${Math.round(r.file_size / 1024)} KB` : '';
  const typeLabel = t({ video: 'detail.type_video', audio: 'detail.type_audio' }[r.media_type] || 'detail.type_image');
  const metaBits = [r.arquivo, typeLabel, sizeKb].filter(Boolean).join(' · ');
  const fallbackWhen = r.file_mtime ? formatWhen(new Date(r.file_mtime * 1000)) : '';

  const classif = [
    r.style && `<span>${t('detail.style')} <strong>${escapeHtml(r.style)}</strong></span>`,
    r.source_work && `<span>${t('detail.work')} <strong>${escapeHtml(r.source_work)}</strong></span>`,
    r.context && `<span>${t('detail.context')} <strong>${escapeHtml(r.context)}</strong></span>`,
    r.humor && `<span>${t('detail.humor')} <strong>${escapeHtml(r.humor)}</strong></span>`,
  ].filter(Boolean).join('');

  asideEl.innerHTML = `
    <header class="detail-head">
      <h3 class="detail-title" id="detail-when">${escapeHtml(fallbackWhen || r.arquivo || t('common.unnamed'))}</h3>
      <p class="detail-where" id="detail-where" hidden></p>
      <p class="detail-meta" title="${escapeHtml(r.arquivo || '')}">${escapeHtml(metaBits)}</p>
    </header>
    <div class="detail-actions">
      ${r.db_id ? `<button class="btn btn-subtle detail-favorite" type="button" data-detail-action="favorite"
           aria-pressed="${r.favorite ? 'true' : 'false'}">${r.favorite ? `♥ ${t('detail.favorite_on')}` : `♡ ${t('detail.favorite')}`}</button>` : ''}
      ${hasFile(r) ? `<a class="btn btn-subtle" href="${escapeHtml(mediaUrl(r.resolved_path))}"
           download="${escapeHtml(r.arquivo || '')}">${t('detail.download')}</a>` : ''}
      ${hasFile(r) ? '<button class="btn btn-subtle" type="button" data-detail-action="rename">' + t('common.rename') + '</button>' : ''}
      ${r.db_id ? '<button class="btn btn-subtle" type="button" data-detail-action="space">' + t('detail.add_to_group') + '</button>' : ''}
      ${r.db_id ? '<button class="btn btn-subtle" type="button" data-detail-action="redo" title="' + t('detail.redo_hint') + '">' + t('detail.redo') + '</button>' : ''}
      ${r.media_type !== 'audio' && window.__irisCapabilities?.similar_search !== false
        ? '<button class="btn btn-subtle" type="button" data-detail-action="similar">' + t('gallery.similar') + '</button>' : ''}
      ${hasFile(r) && canOpenHostFolder() ? `<button class="btn btn-subtle" data-open-folder="${escapeHtml(r.resolved_path)}">${t('detail.open_folder')}</button>` : ''}
      ${r.db_id ? '<button class="btn btn-subtle btn-danger" type="button" data-detail-action="trash">' + t('detail.trash') + '</button>' : ''}
    </div>
    ${section(t('persons.kicker'), '<div class="detail-faces" id="detail-faces">…</div>')}
    ${section(t('albums.title'), `<div class="detail-chips" id="detail-cols">${t('common.loading')}</div>`)}
    <section class="detail-section" id="detail-similar-section" hidden>
      <div class="detail-similar-head">
        <h4>${escapeHtml(t('duplicates.similar'))}</h4>
        <button class="btn-link" type="button" data-detail-action="similar">${escapeHtml(t('page.see_all'))}</button>
      </div>
      <div class="detail-similar-grid" id="detail-similar"></div>
    </section>
    ${section(t('detail.extracted_text'), r.texto_extraido ? `<pre class="detail-pre">${escapeHtml(r.texto_extraido)}</pre>` : '', { open: false })}
    ${section(t('detail.ai_description'), r.descricao_ia ? `<pre class="detail-pre">${escapeHtml(r.descricao_ia)}</pre>` : '', { open: false })}
    ${r.tags ? section(t('detail.tags'), subjectChips(r.tags)) : ''}
    ${classif ? section(t('detail.classification'), `<div class="detail-classif">${classif}</div>`) : ''}
    ${section(t('concepts.kicker'), `<div class="detail-chips" id="detail-concs">${t('common.loading')}</div>`)}
    <section class="detail-section" id="detail-metadata-section">
      <h4>${t('detail.metadata')}</h4>
      <button class="btn btn-subtle" data-detail-action="metadata">${t('detail.show_metadata')}</button>
      <div id="detail-metadata"></div>
    </section>
  `;

  wireAsideActions(r);
  asideEl.querySelectorAll('[data-subject]').forEach((chip) => {
    chip.addEventListener('click', () => {
      closeDetail();
      window.dispatchEvent(new CustomEvent('iris:browse', { detail: { subject: chip.dataset.subject } }));
    });
  });
  loadWhenWhere(r, token, signal);
  loadToggles(r, token, signal);
  loadFaces(r, token, signal);
  loadSimilar(r, token, signal);
}

async function loadSimilar(r, token, signal) {
  if (r.media_type === 'audio' || window.__irisCapabilities?.similar_search === false) return;
  const host = document.getElementById('detail-similar-section');
  const grid = document.getElementById('detail-similar');
  if (!host || !grid) return;
  let items = state.similarByPhoto.get(photoKey(r));
  if (!items) {
    try {
      const data = await searchSimilar(r.index, { top_k: 13, stage: 'first', db_id: r.db_id || '' }, { signal });
      items = (data.results || []).filter((item) => (r.db_id ? item.db_id !== r.db_id : item.index !== r.index)).slice(0, 12);
      state.similarByPhoto.set(photoKey(r), items);
    } catch (_err) {
      return;
    }
  }
  if (token !== state.token || !host.isConnected || !items.length) return;
  grid.innerHTML = items.map((item, pos) => {
    const src = item.thumbnail_url || (item.resolved_path ? mediaUrl(item.resolved_path) : '');
    const alt = escapeHtml(item.arquivo || '');
    return `<button class="detail-similar-thumb" type="button" data-similar-pos="${pos}" title="${alt}" aria-label="${alt}">
      <img src="${escapeHtml(src)}" alt="${alt}" loading="lazy">
    </button>`;
  }).join('');
  grid.querySelectorAll('[data-similar-pos]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const pos = Number(btn.dataset.similarPos);
      openDetail(items, pos);
    });
  });
  host.hidden = false;
}

// When and where the photo was taken, from its metadata, in the heading.
async function loadWhenWhere(r, token, signal) {
  let data = state.metadataByPhoto.get(photoKey(r));
  if (!data) {
    try {
      data = await getRecordMetadata(r.index, { dbId: r.db_id, signal });
      state.metadataByPhoto.set(photoKey(r), data);
    } catch (err) {
      return; // the file date already heads the panel
    }
  }
  if (token !== state.token) return;
  const curated = data.curated || {};
  const when = curated.captured_at ? formatWhen(new Date(curated.captured_at)) : '';
  if (when) document.getElementById('detail-when').textContent = when;
  const where = document.getElementById('detail-where');
  const lat = Number(curated.gps?.lat);
  const lon = Number(curated.gps?.lon);
  if (Number.isFinite(lat) && Number.isFinite(lon) && where) {
    const label = curated.location_label || `${lat}, ${lon}`;
    where.innerHTML = `${escapeHtml(label)} · <a href="https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=16/${lat}/${lon}"
      target="_blank" rel="noopener">${t('detail.see_on_map')}</a>`;
    where.hidden = false;
  }
}

// The heart changes at once and goes back if the server refuses. The record
// object is the gallery's own, so reopening the photo shows the same state.
async function toggleFavorite(r) {
  const button = asideEl.querySelector('[data-detail-action="favorite"]');
  const paint = (on) => {
    if (!button) return;
    button.textContent = on ? `♥ ${t('detail.favorite_on')}` : `♡ ${t('detail.favorite')}`;
    button.setAttribute('aria-pressed', on ? 'true' : 'false');
  };
  const wanted = !r.favorite;
  r.favorite = wanted;
  paint(wanted);
  try {
    await setFavorite(r.index, wanted, r.db_id);
  } catch (err) {
    r.favorite = !wanted;
    paint(!wanted);
    toast(t('detail.favorite_failed'));
  }
}

async function renameCurrent(r) {
  const dot = (r.arquivo || '').lastIndexOf('.');
  const stem = dot > 0 ? r.arquivo.slice(0, dot) : (r.arquivo || '');
  const name = await promptModal({
    kicker: t('common.rename'), title: t('detail.rename_title'), value: stem,
    label: t('detail.rename_label'), confirmLabel: t('common.rename'),
  });
  if (name == null || !name.trim() || name.trim() === stem) return;
  try {
    await renameRecord(r.index, name.trim(), r.db_id);
  } catch (err) {
    toast(err.message, 'error');
    return;
  }
  toast(t('detail.renamed'), 'success');
  window.dispatchEvent(new CustomEvent('iris:library-changed'));
  render();
}

async function addCurrentToSpace(r) {
  let spaces = [];
  try {
    spaces = (await listSpaces()).spaces || [];
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
    return;
  }
  const body = document.createElement('div');
  body.className = 'detail-space-list';
  if (!spaces.length) {
    body.innerHTML = `<p>${t('detail.no_groups')}</p>`;
  }
  const modal = openModal({ kicker: t('detail.share'), title: t('detail.add_to_group'), body });
  for (const space of spaces) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-subtle detail-space-choice';
    button.textContent = space.name;
    button.addEventListener('click', async () => {
      modal.close();
      try {
        const result = await addSpaceItem(space.id, r.db_id);
        toast(t(result.created ? 'detail.sent_to' : 'detail.already_in', { name: space.name }), 'success');
      } catch (err) {
        toast(t('common.error', { message: err.message }), 'error');
      }
    });
    body.appendChild(button);
  }
}

async function trashCurrent(r) {
  const confirmed = await confirmModal(
    t('detail.trash_confirm'),
    { kicker: t('trash.title'), title: t('detail.trash_title'), confirmLabel: t('detail.trash'), danger: true },
  );
  if (!confirmed) return;
  let result;
  try {
    result = await trashRecords([r.db_id]);
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
    return;
  }
  if (result.failed) {
    toast(tn('app.trash_failed', result.failed), 'error');
    return;
  }
  toast(t('detail.trashed'), 'success');
  window.dispatchEvent(new CustomEvent('iris:library-changed'));
  // Records are addressed by their position in the catalogue, which is in id
  // order: every one after the photo that left moves up a place.
  const removed = r.index;
  // The results it holds are named by position.
  state.similarByPhoto.clear();
  // The viewer may have moved on, closed or opened another list meanwhile:
  // the photo that leaves is the one confirmed, wherever it is now.
  const at = state.records.findIndex((record) => samePhoto(record, r));
  const wasShown = at === state.pos;
  state.records = state.records
    .filter((_, i) => i !== at)
    .map((record) => (record.index > removed ? { ...record, index: record.index - 1 } : record));
  if (at >= 0 && at < state.pos) state.pos -= 1;
  if (!state.records.length) {
    closeDetail();
    return;
  }
  state.pos = Math.min(state.pos, state.records.length - 1);
  if (!state.open) return;
  if (wasShown) {
    render();
    return;
  }
  // Another photo is on screen: only its place in the list changed.
  drawPosition();
}

function wireAsideActions(r) {
  asideEl.querySelectorAll('[data-detail-action="similar"]').forEach((similar) => {
    similar.addEventListener('click', () => {
      closeDetail();
      window.dispatchEvent(new CustomEvent('iris:similar', { detail: { index: r.index, db_id: r.db_id } }));
    });
  });
  const metaBtn = asideEl.querySelector('[data-detail-action="metadata"]');
  if (metaBtn) metaBtn.addEventListener('click', () => loadMetadata(r, metaBtn));
  const actions = {
    favorite: toggleFavorite, rename: renameCurrent, space: addCurrentToSpace, trash: trashCurrent, redo: redoCurrent,
  };
  for (const [name, run] of Object.entries(actions)) {
    const button = asideEl.querySelector(`[data-detail-action="${name}"]`);
    if (button) button.addEventListener('click', () => run(r));
  }
}

async function redoCurrent(r) {
  try {
    await redoMyItem(r.db_id);
    toast(t('detail.redo_queued'), 'success');
  } catch (error) {
    toast(t('detail.failed', { message: error.message }), 'error');
  }
}

// ── Collections / concepts toggles ─────────────────────────────────────────

async function getToggleCatalog(signal) {
  const now = Date.now();
  if (toggleCatalogCache && now - toggleCatalogFetchedAt < TOGGLE_CACHE_MS) {
    return toggleCatalogCache;
  }
  const [colData, concData] = await Promise.all([
    listCollections({ signal }),
    listConcepts({ signal }),
  ]);
  toggleCatalogCache = { colData, concData };
  toggleCatalogFetchedAt = Date.now();
  return toggleCatalogCache;
}

async function loadToggles(r, token, signal) {
  try {
    const { colData, concData } = await getToggleCatalog(signal);
    if (token !== state.token) return;

    const inCol = new Set((r.collections || []).map((c) => c.id));
    const inConc = new Set((r.concepts || []).filter((c) => c.confirmed).map((c) => c.id));

    renderAlbumChips(document.getElementById('detail-cols'), colData.collections || [], inCol, r);
    renderToggleChips(
      document.getElementById('detail-concs'), concData.concepts || [], inConc,
      async (id, add) => {
        await setConceptMatch(id, r.db_id, add);
        toast(t(add ? 'detail.concept_confirmed' : 'detail.concept_rejected'), 'success');
      },
    );
  } catch (err) {
    if (err?.name !== 'AbortError') console.warn('detail toggles failed', err);
  }
}

// The albums the photo is in: the name opens the album, as in the app, and ✕
// takes the photo out. The others wait behind "add to an album".
function renderAlbumChips(container, albums, inAlbum, r) {
  if (!container) return;
  container.innerHTML = '';
  const change = async (album, add) => {
    try {
      await setAlbumMember(album.id, r.db_id, add);
      if (add) inAlbum.add(album.id); else inAlbum.delete(album.id);
      r.collections = albums.filter((a) => inAlbum.has(a.id)).map((a) => ({ id: a.id, name: a.name }));
      toast(t(add ? 'detail.album_added' : 'detail.album_removed'), 'success');
      if (container.isConnected) renderAlbumChips(container, albums, inAlbum, r);
    } catch (err) {
      toast(t('common.error', { message: err.message }), 'error');
    }
  };
  const chip = (label, title, run, className = 'detail-chip') => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = className;
    btn.textContent = label;
    if (title) { btn.title = title; btn.setAttribute('aria-label', title); }
    btn.addEventListener('click', run);
    return btn;
  };
  for (const album of albums.filter((a) => inAlbum.has(a.id))) {
    const pair = document.createElement('span');
    pair.className = 'detail-chip-pair';
    pair.append(
      chip(album.name, t('common.open_named', { name: album.name }), () => {
        closeDetail();
        window.dispatchEvent(new CustomEvent('iris:album', { detail: { id: album.id } }));
      }, 'detail-chip active'),
      chip('✕', t('detail.leave_album', { name: album.name }), () => change(album, false)),
    );
    container.append(pair);
  }
  const others = albums.filter((a) => !inAlbum.has(a.id));
  if (others.length) {
    const more = document.createElement('details');
    more.className = 'detail-more-albums';
    const summary = document.createElement('summary');
    summary.textContent = t('detail.add_to_album');
    const list = document.createElement('div');
    list.className = 'detail-chips';
    list.append(...others.map((album) => chip(`+ ${album.name}`, '', () => change(album, true))));
    more.append(summary, list);
    container.append(more);
  } else if (!albums.length) {
    container.innerHTML = `<span class="detail-empty">${t('detail.none')}</span>`;
  }
}

function renderToggleChips(container, items, activeSet, apply) {
  if (!container) return;
  container.innerHTML = '';
  if (!items.length) {
    container.innerHTML = `<span class="detail-empty">${t('detail.none')}</span>`;
    return;
  }
  for (const item of items) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'detail-chip' + (activeSet.has(item.id) ? ' active' : '');
    btn.textContent = item.name;
    btn.addEventListener('click', async () => {
      const adding = !btn.classList.contains('active');
      btn.disabled = true;
      try {
        await apply(item.id, adding);
        btn.classList.toggle('active', adding);
      } catch (err) {
        toast(t('common.error', { message: err.message }), 'error');
      } finally {
        btn.disabled = false;
      }
    });
    container.appendChild(btn);
  }
}

// ── Faces / persons ────────────────────────────────────────────────────────

async function loadFaces(r, token, signal) {
  const container = document.getElementById('detail-faces');
  if (!container) return;
  let faces = [];
  try {
    const data = await getRecordFaces(r.index, { dbId: r.db_id, signal });
    faces = data.faces || [];
  } catch (err) {
    if (err?.name === 'AbortError') return;
    console.warn('detail faces failed', err);
  }
  if (token !== state.token) return;

  const personNames = new Map((r.persons || []).map((p) => [p.id, p.name]));
  container.innerHTML = '';
  if (!faces.length) {
    container.insertAdjacentHTML('beforeend', `<span class="detail-empty">${t('detail.no_faces')}</span>`);
  }
  for (const face of faces) {
    const item = document.createElement('div');
    item.className = 'detail-face';
    const name = face.person_id != null ? (personNames.get(face.person_id) || '') : '';
    const confirmed = face.confirmed
      ? ` <span class="detail-face-confirmed" title="${t('detail.face_confirmed')}">✓</span>`
      : '';
    item.innerHTML = `
      <img src="${escapeHtml(faceThumbUrl(face.id))}" alt="${t('detail.face')}">
      <div class="detail-face-info">
        <span class="detail-face-name">${name ? escapeHtml(name) : `<em>${t(face.person_id != null ? 'persons.unnamed' : 'detail.nobody')}</em>`}${confirmed}</span>
        <span class="detail-face-actions">
          <button class="btn-link" data-face-action="search">${t('detail.find_media')}</button>
          <button class="btn-link" data-face-action="assign">${t(face.person_id != null ? 'detail.other_person' : 'detail.assign_person')}</button>
          ${face.person_id != null ? `<button class="btn-link" data-face-action="reject">${name ? t('detail.not_named', { name: escapeHtml(name) }) : t('detail.not_this_person')}</button>` : ''}
        </span>
      </div>`;
    item.querySelector('[data-face-action="search"]').addEventListener('click', () => {
      closeDetail();
      if (face.person_id != null) {
        window.dispatchEvent(new CustomEvent('iris:person', { detail: { personId: face.person_id } }));
      } else {
        window.dispatchEvent(new CustomEvent('iris:face', { detail: { faceId: face.id } }));
      }
    });
    item.querySelector('[data-face-action="assign"]').addEventListener('click', () => assignFace(r, face));
    item.querySelector('[data-face-action="reject"]')?.addEventListener('click', async () => {
      try {
        await rejectFace(face.id);
        toast(t('detail.rejected_noted', { name: name || t('detail.this_person') }), 'success');
        await refreshAside(r);
      } catch (err) {
        toast(t('common.error', { message: err.message }), 'error');
      }
    });
    container.appendChild(item);
  }

  // People marked by hand, where no face of theirs was detected.
  for (const person of (r.persons || []).filter((p) => p.marked)) {
    const item = document.createElement('div');
    item.className = 'detail-face detail-face-marked';
    item.innerHTML = `
      <span class="detail-face-mark" aria-hidden="true"><svg class="ico" aria-hidden="true"><use href="#i-face"/></svg></span>
      <div class="detail-face-info">
        <span class="detail-face-name">${person.name ? escapeHtml(person.name) : `<em>${t('persons.unnamed')}</em>`}
          <small>${t('detail.marked_by_you')}</small></span>
        <span class="detail-face-actions">
          <button class="btn-link" data-face-action="search">${t('detail.find_media')}</button>
          <button class="btn-link" data-face-action="unmark">${t('detail.unmark')}</button>
        </span>
      </div>`;
    item.querySelector('[data-face-action="search"]').addEventListener('click', () => {
      closeDetail();
      window.dispatchEvent(new CustomEvent('iris:person', { detail: { personId: person.id } }));
    });
    item.querySelector('[data-face-action="unmark"]').addEventListener('click', async () => {
      try {
        await removePersonMedia(person.id, [r.db_id]);
        await refreshAside(r);
      } catch (err) {
        toast(t('common.error', { message: err.message }), 'error');
      }
    });
    container.appendChild(item);
  }

  if (r.db_id) {
    const mark = document.createElement('button');
    mark.className = 'btn btn-subtle detail-mark-person';
    mark.type = 'button';
    mark.textContent = '+ ' + t('detail.mark_person');
    mark.title = t('detail.mark_person_hint');
    mark.addEventListener('click', async () => {
      try {
        const personId = await choosePersonToMark();
        if (personId == null) return;
        await addPersonMedia(personId, [r.db_id]);
        toast(t('detail.person_marked'), 'success');
        await refreshAside(r);
      } catch (err) {
        toast(t('common.error', { message: err.message }), 'error');
      }
    });
    container.appendChild(mark);
  }
}

// Reads the item again so names and people reflect a change made here.
// It is asked for by its lasting id, and drawn only while it is the photo on
// screen: the viewer may have moved on or closed while the change was saved.
async function refreshAside(r) {
  const fresh = await fetchRecord(r.index, { dbId: r.db_id }).catch(() => null);
  if (!fresh || (r.db_id && fresh.db_id !== r.db_id)) return;
  const at = state.records.findIndex((record) => samePhoto(record, r));
  if (at < 0) return;
  state.records[at] = Object.assign({}, state.records[at], fresh);
  if (state.open && at === state.pos) renderAside(state.records[at], state.token);
}

async function assignFace(r, face) {
  let persons = [];
  try {
    const data = await listPersons();
    persons = data.persons || [];
  } catch (err) {
    toast(t('persons.list_failed', { message: err.message }), 'error');
    return;
  }
  const choice = await pickPersonModal({
    persons: persons.filter((p) => p.id !== face.person_id),
    title: t('detail.assign_face'),
    allowCreate: true,
  });
  if (!choice) return;
  try {
    await assignFacePerson(face.id, choice.createName ? { name: choice.createName } : { personId: choice.personId });
    toast(choice.createName ? t('detail.person_created', { name: choice.createName }) : t('detail.face_assigned'), 'success');
    await refreshAside(r);
  } catch (err) {
    toast(t('detail.assign_failed', { message: err.message }), 'error');
  }
}

// ── Metadata ───────────────────────────────────────────────────────────────

function metadataRow(label, value) {
  if (value == null || value === '') return '';
  return `<div class="detail-md-row"><span>${escapeHtml(label)}</span><strong>${escapeHtml(String(value))}</strong></div>`;
}

function fullMetadataTable(entries) {
  const rows = entries
    .filter(([, v]) => v != null && typeof v !== 'object')
    .map(([k, v]) => `<tr><td>${escapeHtml(k)}</td><td>${escapeHtml(String(v))}</td></tr>`)
    .join('');
  return rows ? `<table class="detail-md-table"><tbody>${rows}</tbody></table>` : '';
}

async function loadMetadata(r, btn) {
  btn.disabled = true;
  btn.textContent = t('common.loading');
  const target = document.getElementById('detail-metadata');
  try {
    const data = state.metadataByPhoto.get(photoKey(r)) || await getRecordMetadata(r.index, { dbId: r.db_id, signal: state.abortController?.signal });
    state.metadataByPhoto.set(photoKey(r), data);
    const c = data.curated || {};
    let html = '';

    const gps = c.gps
      ? `<a href="https://www.openstreetmap.org/?mlat=${c.gps.lat}&mlon=${c.gps.lon}#map=16/${c.gps.lat}/${c.gps.lon}" target="_blank" rel="noopener">${escapeHtml(c.location_label || `${c.gps.lat}, ${c.gps.lon}`)}</a>`
      : '';
    const curatedRows = [
      metadataRow(t('detail.md_captured'), c.captured_at ? c.captured_at.replace('T', ' ') : ''),
      metadataRow(t('detail.md_device'), c.device),
      metadataRow(t('detail.md_source_app'), c.source_app),
      gps ? `<div class="detail-md-row"><span>${t('detail.md_place')}</span><strong>${gps}</strong></div>` : '',
    ].filter(Boolean).join('');
    html += curatedRows || `<span class="detail-empty">${t('detail.md_none')}</span>`;

    const full = data.full || {};
    let fullHtml = '';
    if (full.kind === 'image') {
      const base = fullMetadataTable([
        [t('detail.md_format'), full.format], [t('detail.md_dimensions'), full.width && full.height ? `${full.width} × ${full.height}` : ''], [t('detail.md_mode'), full.mode],
      ]);
      const exif = full.exif ? fullMetadataTable(Object.entries(full.exif)) : '';
      fullHtml = base + exif;
    } else if (full.kind === 'video') {
      const fmt = full.format || {};
      const parts = [fullMetadataTable([
        [t('detail.md_container'), fmt.format_long_name || fmt.format_name],
        [t('detail.md_duration'), fmt.duration ? `${Number(fmt.duration).toFixed(1)} s` : ''],
        [t('detail.md_bitrate'), fmt.bit_rate ? `${Math.round(fmt.bit_rate / 1000)} kb/s` : ''],
      ])];
      for (const s of full.streams || []) {
        parts.push(`<p class="detail-md-stream">${escapeHtml(s.codec_type || 'stream')}</p>`);
        parts.push(fullMetadataTable([
          [t('detail.md_codec'), s.codec_long_name || s.codec_name],
          [t('detail.md_dimensions'), s.width && s.height ? `${s.width} × ${s.height}` : ''],
          ['FPS', s.avg_frame_rate && s.avg_frame_rate !== '0/0' ? s.avg_frame_rate : ''],
          [t('detail.md_channels'), s.channels], [t('detail.md_sample_rate'), s.sample_rate ? `${s.sample_rate} Hz` : ''],
        ]));
      }
      fullHtml = parts.join('');
    }
    if (!data.path_exists) {
      fullHtml = `<span class="detail-empty">${t('detail.md_no_original')}</span>`;
    }
    if (fullHtml) {
      html += `<details class="detail-md-full"><summary>${t('detail.md_all')}</summary>${fullHtml}</details>`;
    }
    target.innerHTML = html;
    btn.remove();
  } catch (err) {
    btn.disabled = false;
    btn.textContent = t('detail.show_metadata');
    toast(t('detail.md_failed', { message: err.message }), 'error');
  }
}

// ── Global wiring ──────────────────────────────────────────────────────────

if (modal) {
  closeBtn.addEventListener('click', closeDetail);
  modal.querySelector('[data-info-toggle]')?.addEventListener('click', () => toggleInfoPanel());
  try { if (localStorage.getItem('irisViewerInfoHidden') === '1') toggleInfoPanel(true); } catch { /* private mode */ }
  prevBtn.addEventListener('click', () => nav(-1));
  nextBtn.addEventListener('click', () => nav(1));

  // Click on the media toggles immersive mode; click on the empty stage closes.
  modal.querySelector('.detail-stage').addEventListener('click', (e) => {
    if (e.target.closest('.detail-nav, .detail-close, .detail-counter, .detail-info-toggle')) return;
    if (e.target.closest('#detail-media')) {
      modal.classList.toggle('immersive');
    } else {
      closeDetail();
    }
  });

  document.addEventListener('keydown', (e) => {
    if (!state.open) return;
    if (e.target.matches('input, textarea, select, [contenteditable="true"]')) return;
    if (document.querySelector('.app-modal')) return; // a dialog is on top
    if (e.key === 'Escape') {
      e.preventDefault();
      if (modal.classList.contains('immersive')) modal.classList.remove('immersive');
      else closeDetail();
    }
    if (e.key === 'ArrowLeft') { e.preventDefault(); nav(-1); }
    if (e.key === 'ArrowRight') { e.preventDefault(); nav(1); }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    // Shortcuts press the same buttons the panel shows, so a confirmation or
    // a refusal behaves as it does with the mouse.
    const press = (action) => asideEl.querySelector(`[data-detail-action="${action}"]`)?.click();
    if (e.key === 'f' || e.key === 'F') { e.preventDefault(); press('favorite'); }
    if (e.key === 'Delete') { e.preventDefault(); press('trash'); }
    if (e.key === 'i' || e.key === 'I') { e.preventDefault(); toggleInfoPanel(); }
  }, true);
}

// The information panel can be folded away for a larger photo; the choice
// sticks for the next photos and visits.
function toggleInfoPanel(force) {
  const hidden = modal.classList.toggle('info-hidden', force);
  try { localStorage.setItem('irisViewerInfoHidden', hidden ? '1' : '0'); } catch { /* private mode */ }
  modal.querySelector('[data-info-toggle]')?.setAttribute('aria-pressed', String(!hidden));
}

// Other tabs still open details by index (single-item mode).
window.addEventListener('iris:detail', (e) => {
  if (e.detail && typeof e.detail.index === 'number') openDetailByIndex(e.detail.index, e.detail.db_id);
});
