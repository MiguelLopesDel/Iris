/* ── Iris Collections module ────────────────────────────────────────────────
   Albums as a grid of covers; an album opens as a grid of its photos, and a
   photo opens the viewer over the album. */

import { listCollections, createCollection, renameCollection, deleteCollection, getCollectionMembers, removeCollectionMembers, escapeHtml, fetchDocumentKinds, fetchDocumentsOfKind, fetchSmartAlbums, setCollectionCover } from './api.js?v=76';
import { albumLabel } from './gallery_filters.js?v=14';
import { openDetail } from './detail.js?v=38';
import { confirmModal, promptModal, toast } from './ui.js?v=21';
const { t, tn } = window.irisI18n;

let openAlbum = null;  // { id, name, records } while an album is open; a kind of document has `kind`, no id
const ALBUMS_CACHE_TTL_MS = 60_000;
let cachedSmartAlbums = null;
let cachedSmartAlbumsAt = 0;
let smartAlbumsInFlight = null;
let cachedCollections = null;
let cachedCollectionsAt = 0;
let collectionsInFlight = null;
let cachedDocumentKinds = null;

function invalidateAlbumsCache() {
  cachedDocumentKinds = null;
  cachedSmartAlbums = null;
  cachedSmartAlbumsAt = 0;
  cachedCollections = null;
  cachedCollectionsAt = 0;
}

window.addEventListener('iris:library-changed', invalidateAlbumsCache);

export function initCollections() {
  document.getElementById('btn-new-collection').onclick = createAlbum;
  if (openAlbum?.kind) showDocuments(openAlbum.kind, openAlbum.name);
  else if (openAlbum) showAlbum(openAlbum.id);
  else loadCollections();
}

// The album to show when the tab opens (a photo's album chip leads here).
export function showAlbumNext(id) {
  openAlbum = { id, name: '', records: [] };
}

// What to tell the person when an album could not be created or renamed.
export function albumNameError(err, name) {
  return err.status === 409 ? t('albums.name_taken', { name }) : t('common.error', { message: err.message });
}

async function createAlbum() {
  const name = await promptModal({ kicker: t('albums.kicker'), title: t('albums.new'), label: t('albums.name'), placeholder: t('albums.name_example') });
  if (!name || !name.trim()) return;
  try {
    await createCollection(name.trim());
  } catch (err) {
    toast(albumNameError(err, name.trim()), 'error');
    return;
  }
  invalidateAlbumsCache();
  toast(t('albums.created'), 'success');
  loadCollections();
}

function countLabel(n) {
  return tn('common.items', n || 0, { count: (n || 0).toLocaleString(window.irisI18n.locale()) });
}

function renderSmartAlbums(albums) {
  const section = document.getElementById('smart-albums-section');
  const grid = document.getElementById('smart-albums');
  if (!section || !grid) return;
  const shown = (albums || []).filter((album) => album.key !== 'all' && album.count);
  section.hidden = !shown.length;
  grid.innerHTML = shown.map((album) => `
    <button type="button" class="album-card" data-smart-album="${escapeHtml(album.key)}"
      aria-label="${escapeHtml(t('common.open_named', { name: albumLabel(album.key) }))}">
      <span class="album-cover">${album.cover_url
        ? `<img src="${escapeHtml(album.cover_url)}" alt="" loading="lazy">`
        : '<span class="album-cover-empty" aria-hidden="true"><svg class="ico" aria-hidden="true"><use href="#i-album"/></svg></span>'}</span>
      <span class="album-name">${escapeHtml(albumLabel(album.key))}</span>
      <span class="album-count">${countLabel(album.count)}</span>
    </button>`).join('');
  if (!grid.dataset.bound) {
    grid.dataset.bound = '1';
    grid.addEventListener('click', (event) => {
      const card = event.target.closest('[data-smart-album]');
      if (!card) return;
      window.dispatchEvent(new CustomEvent('iris:browse', { detail: { album: card.dataset.smartAlbum } }));
    });
  }
}

// The albums the library makes by itself (camera, screenshots, videos…), as in
// the app: opening one shows the gallery through that album's filter.
async function loadSmartAlbums() {
  const section = document.getElementById('smart-albums-section');
  const grid = document.getElementById('smart-albums');
  if (!section || !grid) return;
  if (cachedSmartAlbums && Date.now() - cachedSmartAlbumsAt < ALBUMS_CACHE_TTL_MS) {
    renderSmartAlbums(cachedSmartAlbums);
    return;
  }
  try {
    if (!smartAlbumsInFlight) {
      smartAlbumsInFlight = fetchSmartAlbums()
        .then(({ albums }) => {
          cachedSmartAlbums = albums || [];
          cachedSmartAlbumsAt = Date.now();
          return cachedSmartAlbums;
        })
        .finally(() => { smartAlbumsInFlight = null; });
    }
    const albums = await smartAlbumsInFlight;
    if (!openAlbum) renderSmartAlbums(albums);
  } catch {
    if (!cachedSmartAlbums) section.hidden = true;
  }
}

function renderCollectionsList(collections) {
  const container = document.getElementById('collections-tab-list');
  if (!collections.length) {
    container.className = 'entity-list';
    container.innerHTML = `<div class="empty-state"><span class="empty-state-icon"><svg class="ico" aria-hidden="true"><use href="#i-album"/></svg></span><p>${t('albums.none')}</p><small>${t('albums.none_hint')}</small></div>`;
    return;
  }
  container.className = 'album-grid';
  container.innerHTML = collections.map((c) => `
    <button type="button" class="album-card" data-album="${c.id}" aria-label="${escapeHtml(t('common.open_named', { name: c.name || '' }))}">
      <span class="album-cover">${c.cover_url
        ? `<img src="${escapeHtml(c.cover_url)}" alt="" loading="lazy">`
        : '<span class="album-cover-empty" aria-hidden="true"><svg class="ico" aria-hidden="true"><use href="#i-album"/></svg></span>'}</span>
      <span class="album-name">${escapeHtml(c.name || t('common.unnamed'))}</span>
      <span class="album-count">${countLabel(c.count)}</span>
    </button>`).join('');
}

async function loadCollections() {
  openAlbum = null;
  loadSmartAlbums();
  loadDocumentKinds();
  const container = document.getElementById('collections-tab-list');
  document.getElementById('btn-new-collection').hidden = false;
  if (cachedCollections && Date.now() - cachedCollectionsAt < ALBUMS_CACHE_TTL_MS) {
    renderCollectionsList(cachedCollections);
    return;
  }
  try {
    if (!collectionsInFlight) {
      collectionsInFlight = listCollections()
        .then((data) => {
          cachedCollections = data.collections || [];
          cachedCollectionsAt = Date.now();
          return cachedCollections;
        })
        .finally(() => { collectionsInFlight = null; });
    }
    const collections = await collectionsInFlight;
    if (!openAlbum) renderCollectionsList(collections);
  } catch (err) {
    container.innerHTML = `<p style="color:var(--accent);">${escapeHtml(t('common.error', { message: err.message }))}</p>`;
  }
}

function renderDocumentKinds(kinds) {
  const section = document.getElementById('documents-section');
  const grid = document.getElementById('document-kinds');
  if (!section || !grid) return;
  section.hidden = !kinds.length;
  grid.innerHTML = kinds.map((kind) => `
    <button type="button" class="album-card" data-document-kind="${escapeHtml(kind.key)}" data-document-title="${escapeHtml(kind.title)}"
      aria-label="${escapeHtml(t('common.open_named', { name: kind.title }))}">
      <span class="album-cover">${kind.cover?.thumbnail_url
        ? `<img src="${escapeHtml(kind.cover.thumbnail_url)}" alt="" loading="lazy">`
        : '<span class="album-cover-empty" aria-hidden="true"><svg class="ico" aria-hidden="true"><use href="#i-album"/></svg></span>'}</span>
      <span class="album-name">${escapeHtml(kind.title)}</span>
      <span class="album-count">${countLabel(kind.count)}</span>
    </button>`).join('');
}

// The photos that are documents, as in the app. The page works without them.
async function loadDocumentKinds() {
  try {
    if (!cachedDocumentKinds) cachedDocumentKinds = (await fetchDocumentKinds()).kinds || [];
    if (!openAlbum) renderDocumentKinds(cachedDocumentKinds);
  } catch (err) {
    console.warn('documents failed', err);
  }
}

function openingAlbum() {
  const container = document.getElementById('collections-tab-list');
  document.getElementById('btn-new-collection').hidden = true;
  document.getElementById('smart-albums-section').hidden = true;
  document.getElementById('documents-section').hidden = true;
  container.className = 'album-view';
  container.innerHTML = `<p style="color:var(--text-muted);">${t('common.loading')}</p>`;
  return container;
}

async function showDocuments(kind, title) {
  const container = openingAlbum();
  const opened = { kind, name: title, records: [] };
  openAlbum = opened;
  try {
    let page = 1;
    let pages = 1;
    do {
      const data = await fetchDocumentsOfKind(kind, page);
      if (openAlbum !== opened) return; // left meanwhile
      opened.records.push(...(data.records || []));
      pages = data.total_pages || 1;
      page += 1;
    } while (page <= pages);
    renderAlbum();
  } catch (err) {
    if (openAlbum !== opened) return;
    container.innerHTML = `<p style="color:var(--accent);">${escapeHtml(t('common.error', { message: err.message }))}</p>`;
  }
}

async function showAlbum(id) {
  const container = openingAlbum();
  const opened = { id, name: '', records: [] };
  openAlbum = opened;
  try {
    const [list, members] = await Promise.all([listCollections(), getCollectionMembers(id)]);
    if (openAlbum !== opened) return; // left meanwhile
    const album = list.collections.find((c) => c.id === id);
    if (!album) {
      loadCollections();
      return;
    }
    opened.name = album.name || '';
    opened.records = members.records || [];
    renderAlbum();
  } catch (err) {
    if (openAlbum !== opened) return;
    container.innerHTML = `<p style="color:var(--accent);">${escapeHtml(t('common.error', { message: err.message }))}</p>`;
  }
}

function renderAlbum() {
  const container = document.getElementById('collections-tab-list');
  const { name, records, kind } = openAlbum;
  const tiles = records.map((r, pos) => `
    <div class="media-card" title="${escapeHtml(r.arquivo || '')}">
      <div class="media-card-img">
        ${r.thumbnail_url
          ? `<img src="${escapeHtml(r.thumbnail_url)}" alt="${escapeHtml(r.arquivo || '')}" loading="lazy" data-album-open="${pos}">`
          : `<button class="tile-missing" type="button" data-album-open="${pos}" aria-label="${escapeHtml(t('common.open_named', { name: r.arquivo || '' }))}"><span aria-hidden="true">${`<svg class="ico ico-em"><use href="#i-${{ video: 'video', audio: 'music' }[r.media_type] || 'photos'}"/></svg>`}</span></button>`}
        ${kind ? '' : `<div class="tile-actions">
          <button class="tile-action" type="button" data-album-cover="${r.db_id}"
                  title="${t('albums.use_as_cover')}" aria-label="${escapeHtml(t('albums.use_named_as_cover', { name: r.arquivo || '' }))}"><svg class="ico ico-em" aria-hidden="true"><use href="#i-photos"/></svg></button>
          <button class="tile-action" type="button" data-album-remove="${r.db_id}"
                  title="${t('albums.remove_item')}" aria-label="${escapeHtml(t('albums.remove_named', { name: r.arquivo || '' }))}">✕</button>
        </div>`}
      </div>
    </div>`).join('');
  container.innerHTML = `
    <div class="album-head">
      <button type="button" class="btn btn-subtle" data-album-back>← ${t('albums.title')}</button>
      <div class="album-head-title">
        <h2>${escapeHtml(name || t('common.unnamed'))}</h2>
        <span class="album-count">${countLabel(records.length)}</span>
      </div>
      ${kind ? '' : `<div class="album-head-actions">
        <button type="button" class="btn btn-subtle" data-album-rename>${t('common.rename')}</button>
        <button type="button" class="btn btn-subtle btn-danger-text" data-album-delete>${t('albums.delete')}</button>
      </div>`}
    </div>
    ${records.length
      ? `<div class="media-grid timeline album-photos">${tiles}</div>`
      : `<div class="empty-state"><span class="empty-state-icon"><svg class="ico" aria-hidden="true"><use href="#i-album"/></svg></span><p>${t('albums.empty')}</p><small>${t('albums.empty_hint')}</small></div>`}`;
}

async function renameAlbum() {
  const name = await promptModal({ kicker: t('albums.kicker'), title: t('albums.rename'), label: t('common.new_name'), value: openAlbum.name });
  if (!name || !name.trim()) return;
  try {
    await renameCollection(openAlbum.id, name.trim());
  } catch (err) {
    toast(albumNameError(err, name.trim()), 'error');
    return;
  }
  toast(t('albums.renamed'), 'success');
  invalidateAlbumsCache();
  openAlbum.name = name.trim();
  renderAlbum();
}

async function deleteAlbum() {
  const ok = await confirmModal(t('albums.delete_confirm'), { kicker: t('albums.kicker'), title: t('albums.delete_title', { name: openAlbum.name }), confirmLabel: t('common.delete'), danger: true });
  if (!ok) return;
  try {
    await deleteCollection(openAlbum.id);
    invalidateAlbumsCache();
    toast(t('albums.deleted'), 'success');
    loadCollections();
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
  }
}

async function useAsCover(dbId) {
  try {
    await setCollectionCover(openAlbum.id, dbId);
    invalidateAlbumsCache();
    toast(t('albums.cover_changed'), 'success');
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
  }
}

async function removeFromAlbum(dbId) {
  try {
    await removeCollectionMembers(openAlbum.id, [dbId]);
    invalidateAlbumsCache();
    openAlbum.records = openAlbum.records.filter((r) => r.db_id !== dbId);
    renderAlbum();
    toast(t('albums.removed_item'), 'success');
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
  }
}

document.addEventListener('click', (event) => {
  const pane = document.getElementById('tab-collections');
  if (!pane || !pane.contains(event.target)) return;
  const card = event.target.closest('[data-album]');
  if (card) return void showAlbum(parseInt(card.dataset.album, 10));
  if (event.target.closest('[data-album-back]')) return void loadCollections();
  if (event.target.closest('[data-album-rename]')) return void renameAlbum();
  if (event.target.closest('[data-album-delete]')) return void deleteAlbum();
  const kind = event.target.closest('[data-document-kind]');
  if (kind) return void showDocuments(kind.dataset.documentKind, kind.dataset.documentTitle);
  const cover = event.target.closest('[data-album-cover]');
  if (cover) return void useAsCover(parseInt(cover.dataset.albumCover, 10));
  const remove = event.target.closest('[data-album-remove]');
  if (remove) return void removeFromAlbum(parseInt(remove.dataset.albumRemove, 10));
  const open = event.target.closest('[data-album-open]');
  if (open && openAlbum) openDetail(openAlbum.records, parseInt(open.dataset.albumOpen, 10));
});
