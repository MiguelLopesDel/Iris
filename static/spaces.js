/* ── Shared spaces ─────────────────────────────────────────────────────────
   Galleries of their own, shared with other accounts of this server. Nothing
   from the private library shows up here unless someone sends it; removing a
   private copy never removes the space's one. The server enforces every
   permission; the interface only hides what a role cannot do. */

import {
  addSpaceItem,
  addToSpaceAlbum,
  createSpaceAlbum,
  deleteSpaceAlbum,
  listAlbumItems,
  listSpaceAlbums,
  removeFromSpaceAlbum,
  renameSpaceAlbum,
  searchSpace,
  addSpaceMember,
  changeSpaceMemberRole,
  createSpace,
  escapeHtml,
  getSpace,
  getSpaceStorage,
  listSpaceItems,
  listSpaceMembers,
  listSpaces,
  listSpaceTrash,
  removeSpaceItem,
  removeSpaceMember,
  restoreSpaceItem,
  saveSpaceItem,
} from './api.js?v=76';
import { confirmModal, openModal, promptModal, toast } from './ui.js?v=21';
const { t, tn } = window.irisI18n;

const ROLE_LABELS = { viewer: 'spaces.role_viewer', contributor: 'spaces.role_contributor', manager: 'spaces.role_manager' };
const roleLabel = (role) => (ROLE_LABELS[role] ? t(ROLE_LABELS[role]) : role);
const CAN_ADD = new Set(['contributor', 'manager']);

let initialized = false;
let current = null; // { id, name, role, trashDays }
let itemsCursor = null;
let trashCursor = null;
let album = null; // the album open in the Álbuns tab
let albumCursor = null;

/* Each area shows the answer to its latest request only: a slow one, from the
   group or album just left, must not fill the page of the one open now. */
const latest = {};
function newest(area) {
  const mine = (latest[area] || 0) + 1;
  latest[area] = mine;
  return () => latest[area] === mine;
}

const $ = (id) => document.getElementById(id);

function formatBytes(bytes) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = Number(bytes) || 0;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return `${value.toFixed(unit ? 1 : 0)} ${units[unit]}`;
}

function formatDate(iso) {
  return iso ? new Date(iso).toLocaleDateString(window.irisI18n.locale(), { dateStyle: 'medium' }) : '';
}

// ── List of spaces ──────────────────────────────────────────────────────

async function showList() {
  current = null;
  $('space-view').hidden = true;
  $('spaces-list-view').hidden = false;
  const container = $('spaces-list');
  container.innerHTML = `<p class="filter-empty">${t('common.loading')}</p>`;
  try {
    const { spaces } = await listSpaces();
    container.innerHTML = spaces.length
      ? spaces.map((space) => `
          <button class="space-card" type="button" data-open-space="${space.id}">
            <b>${escapeHtml(space.name)}</b>
            <span>${roleLabel(space.role)}</span>
          </button>`).join('')
      : `<div class="empty-state"><span class="empty-state-icon"><svg class="ico" aria-hidden="true"><use href="#i-group"/></svg></span>
           <p>${t('spaces.none')}</p>
           <small>${t('spaces.none_hint')}</small></div>`;
  } catch (error) {
    container.innerHTML = `<p class="danger-text">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

async function newSpace() {
  const name = await promptModal({
    kicker: t('spaces.kicker'), title: t('spaces.new'), label: t('albums.name'),
    placeholder: t('spaces.name_example'), confirmLabel: t('common.create'),
  });
  if (!name || !name.trim()) return;
  try {
    const { space } = await createSpace(name.trim());
    toast(t('spaces.created', { name: space.name }), 'success');
    openSpace(space.id);
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
}

// ── One space ───────────────────────────────────────────────────────────

async function openSpace(id) {
  try {
    const [{ space }, storage] = await Promise.all([getSpace(id), getSpaceStorage(id)]);
    current = { id: space.id, name: space.name, role: space.role, trashDays: storage.trash_days };
    $('spaces-list-view').hidden = true;
    $('space-view').hidden = false;
    $('space-name').textContent = space.name;
    $('space-search-input').value = '';
    $('space-search-clear').hidden = true;
    $('space-meta').textContent = t('spaces.your_role', { role: roleLabel(space.role) })
      + ` · ${t('spaces.storage', { used: formatBytes(storage.used_bytes), quota: formatBytes(storage.quota_bytes) })}`;
    document.querySelector('[data-space-view="trash"]').hidden = !CAN_ADD.has(space.role);
    $('space-invite').hidden = space.role !== 'manager';
    $('space-items-hint').textContent = CAN_ADD.has(space.role)
      ? t('spaces.add_hint')
      : t('spaces.viewer_hint');
    showPanel('items');
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
    showList();
  }
}

function showPanel(name) {
  document.querySelectorAll('[data-space-view]').forEach((button) => {
    button.classList.toggle('active', button.dataset.spaceView === name);
  });
  document.querySelectorAll('[data-space-panel]').forEach((panel) => {
    panel.hidden = panel.dataset.spacePanel !== name;
  });
  if (name === 'items') loadItems(true);
  if (name === 'albums') showAlbums();
  if (name === 'members') loadMembers();
  if (name === 'trash') loadTrash(true);
}

function itemCard(item, { inAlbum = false } = {}) {
  const name = escapeHtml(item.name);
  const media = item.media_type === 'video'
    ? `<a href="${escapeHtml(item.original_url)}" target="_blank" rel="noopener">
         <img src="${escapeHtml(item.thumbnail_url)}" loading="lazy" alt="${name}">
         <span class="play-overlay" aria-hidden="true">▶</span></a>`
    : `<img src="${escapeHtml(item.thumbnail_url)}" loading="lazy" alt="${name}"
         data-lightbox-src="${escapeHtml(item.original_url)}" data-lightbox-title="${name}">`;
  const author = item.added_by_username ? escapeHtml(t('spaces.by', { name: item.added_by_username })) : t('spaces.removed_account');
  return `<div class="media-card" data-space-item="${item.id}">
    <div class="media-card-img">${media}</div>
    <div class="media-card-body">
      <div class="caption" title="${name}">${name}</div>
      <div class="space-item-author">${author} · ${formatDate(item.added_at)}</div>
      <div class="actions">
        <button class="btn" type="button" data-space-save="${item.id}" title="${t('spaces.save_hint')}">${t('common.save')}</button>
        <a class="btn" href="${escapeHtml(item.original_url)}" download="${name}">${t('detail.download')}</a>
        ${inAlbum
          ? `<button class="btn" type="button" data-album-drop="${item.id}">${t('albums.remove_item')}</button>`
          : `${CAN_ADD.has(current?.role) ? `<button class="btn" type="button" data-album-pick="${item.id}">${t('spaces.album')}</button>` : ''}
             ${item.can_remove ? `<button class="btn" type="button" data-space-remove="${item.id}">${t('common.remove')}</button>` : ''}`}
      </div>
    </div>
  </div>`;
}

let loadingItems = false;

async function loadItems(reset) {
  if (!current || (loadingItems && !reset)) return;
  loadingItems = true;
  const wanted = newest('items');
  const grid = $('space-items');
  const moreBtn = $('space-more');
  if (moreBtn) moreBtn.disabled = true;
  if (reset) {
    itemsCursor = null;
    grid.innerHTML = `<p class="filter-empty">${t('common.loading')}</p>`;
  }
  try {
    const page = await listSpaceItems(current.id, { before: itemsCursor });
    if (!wanted()) return;
    if (reset) grid.innerHTML = '';
    grid.insertAdjacentHTML('beforeend', page.items.map((item) => itemCard(item)).join(''));
    if (reset && !page.items.length) {
      grid.innerHTML = `<div class="empty-state"><span class="empty-state-icon"><svg class="ico" aria-hidden="true"><use href="#i-group"/></svg></span>
        <p>${t('spaces.no_photos')}</p></div>`;
    }
    itemsCursor = page.next_before;
    moreBtn.hidden = !itemsCursor;
  } catch (error) {
    if (!wanted()) return;
    grid.innerHTML = `<p class="danger-text">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  } finally {
    if (wanted()) {
      loadingItems = false;
      if (moreBtn) moreBtn.disabled = false;
    }
  }
}

async function saveItem(itemId, button) {
  button.disabled = true;
  try {
    const result = await saveSpaceItem(current.id, itemId);
    toast(result.state === 'duplicate'
      ? t('spaces.already_saved')
      : t('spaces.saved'), 'success');
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  } finally {
    button.disabled = false;
  }
}

async function removeItem(itemId) {
  const ok = await confirmModal(
    tn('spaces.remove_confirm', current.trashDays),
    { kicker: current.name, title: t('spaces.remove_title'), confirmLabel: t('common.remove'), danger: true },
  );
  if (!ok) return;
  try {
    await removeSpaceItem(current.id, itemId);
    document.querySelector(`[data-space-item="${itemId}"]`)?.remove();
    toast(t('spaces.removed'), 'success');
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
}

// ── Search ──────────────────────────────────────────────────────────────

async function search(event) {
  event.preventDefault();
  const q = $('space-search-input').value.trim();
  if (!q) return loadItems(true);
  const wanted = newest('items');
  const grid = $('space-items');
  grid.innerHTML = `<p class="filter-empty">${t('gallery.searching')}</p>`;
  $('space-more').hidden = true;
  $('space-search-clear').hidden = false;
  try {
    const result = await searchSpace(current.id, q);
    if (!wanted()) return null;
    grid.innerHTML = result.items.length
      ? result.items.map((item) => itemCard(item)).join('')
      : `<div class="empty-state"><span class="empty-state-icon"><svg class="ico" aria-hidden="true"><use href="#i-search"/></svg></span>
           <p>${t('spaces.nothing_found')}</p></div>`;
    $('space-items-hint').textContent = result.semantic
      ? t('spaces.results_semantic')
      : t('spaces.results_text');
  } catch (error) {
    if (!wanted()) return null;
    grid.innerHTML = `<p class="danger-text">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
  return null;
}

function clearSearch() {
  $('space-search-input').value = '';
  $('space-search-clear').hidden = true;
  loadItems(true);
}

// ── Albums ──────────────────────────────────────────────────────────────

async function showAlbums() {
  album = null;
  $('space-album-view').hidden = true;
  $('space-albums-list-view').hidden = false;
  const container = $('space-albums');
  const wanted = newest('albums');
  container.innerHTML = `<p class="filter-empty">${t('common.loading')}</p>`;
  try {
    const { albums, can_create: canCreate } = await listSpaceAlbums(current.id);
    if (!wanted()) return;
    $('space-album-new').hidden = !canCreate;
    container.innerHTML = albums.length
      ? albums.map((entry) => `
          <button class="space-card space-album-card" type="button" data-open-album="${entry.id}">
            ${entry.cover_url ? `<img src="${escapeHtml(entry.cover_url)}" alt="" loading="lazy">` : '<span class="space-album-empty"><svg class="ico" aria-hidden="true"><use href="#i-album"/></svg></span>'}
            <b>${escapeHtml(entry.name)}</b>
            <span>${tn('spaces.photos', entry.count)}</span>
          </button>`).join('')
      : `<p class="filter-empty">${t('spaces.no_albums')}</p>`;
    container.dataset.albums = JSON.stringify(albums);
  } catch (error) {
    if (!wanted()) return;
    container.innerHTML = `<p class="danger-text">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

async function newAlbum() {
  const name = await promptModal({ kicker: current.name, title: t('albums.new'), label: t('albums.name'), confirmLabel: t('common.create') });
  if (!name || !name.trim()) return null;
  try {
    const { album: created } = await createSpaceAlbum(current.id, name.trim());
    toast(t('spaces.album_created', { name: created.name }), 'success');
    return created;
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
    return null;
  }
}

function openAlbum(entry) {
  album = entry;
  $('space-albums-list-view').hidden = true;
  $('space-album-view').hidden = false;
  $('space-album-name').textContent = entry.name;
  $('space-album-rename').hidden = !entry.can_edit;
  $('space-album-delete').hidden = !entry.can_edit;
  loadAlbumItems(true);
}

let loadingAlbumItems = false;

async function loadAlbumItems(reset) {
  if (loadingAlbumItems && !reset) return;
  loadingAlbumItems = true;
  const wanted = newest('album');
  const grid = $('space-album-items');
  const moreBtn = $('space-album-more');
  if (moreBtn) moreBtn.disabled = true;
  if (reset) {
    albumCursor = null;
    grid.innerHTML = `<p class="filter-empty">${t('common.loading')}</p>`;
  }
  try {
    const page = await listAlbumItems(current.id, album.id, { before: albumCursor });
    if (!wanted()) return;
    if (reset) grid.innerHTML = '';
    grid.insertAdjacentHTML('beforeend', page.items.map((item) => itemCard(item, { inAlbum: true })).join(''));
    if (reset && !page.items.length) {
      grid.innerHTML = `<p class="filter-empty">${t('spaces.album_empty')}</p>`;
    }
    albumCursor = page.next_before;
    moreBtn.hidden = !albumCursor;
  } catch (error) {
    if (!wanted()) return;
    grid.innerHTML = `<p class="danger-text">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  } finally {
    if (wanted()) {
      loadingAlbumItems = false;
      if (moreBtn) moreBtn.disabled = false;
    }
  }
}

async function renameAlbum() {
  const name = await promptModal({ kicker: current.name, title: t('albums.rename'), label: t('albums.name'), value: album.name });
  if (!name || !name.trim()) return;
  try {
    const { album: renamed } = await renameSpaceAlbum(current.id, album.id, name.trim());
    album = renamed;
    $('space-album-name').textContent = renamed.name;
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
}

async function deleteAlbum() {
  const ok = await confirmModal(t('spaces.album_delete_confirm'),
    { kicker: current.name, title: t('spaces.album_delete_title', { name: album.name }), confirmLabel: t('common.erase'), danger: true });
  if (!ok) return;
  try {
    await deleteSpaceAlbum(current.id, album.id);
    toast(t('spaces.album_deleted'), 'success');
    showAlbums();
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
}

async function dropFromAlbum(itemId) {
  try {
    await removeFromSpaceAlbum(current.id, album.id, itemId);
    document.querySelector(`#space-album-items [data-space-item="${itemId}"]`)?.remove();
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
}

/** Put one photo of the space into an album, creating one if needed. */
async function pickAlbum(itemId) {
  let albums;
  try {
    albums = (await listSpaceAlbums(current.id)).albums;
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
    return;
  }
  const modal = openModal({
    kicker: current.name,
    title: t('spaces.put_in_album'),
    body: albums.map((entry) => `<button class="collection-choice" type="button" data-choose-album="${entry.id}">
        <strong>${escapeHtml(entry.name)}</strong><span>${tn('spaces.photos', entry.count)}</span></button>`).join('')
      + `<button class="btn btn-subtle" type="button" data-choose-album="new">+ ${t('albums.new')}</button>`,
  });
  modal.body.addEventListener('click', async (event) => {
    const choice = event.target.closest('[data-choose-album]')?.dataset.chooseAlbum;
    if (!choice) return;
    modal.close();
    const target = choice === 'new' ? await newAlbum() : albums.find((a) => String(a.id) === choice);
    if (!target) return;
    try {
      const { added } = await addToSpaceAlbum(current.id, target.id, [Number(itemId)]);
      toast(t(added ? 'spaces.put_in' : 'spaces.already_in', { name: target.name }), 'success');
    } catch (error) {
      toast(t('common.error', { message: error.message }), 'error');
    }
  });
}

// ── Members ─────────────────────────────────────────────────────────────

async function loadMembers() {
  const container = $('space-members');
  const wanted = newest('members');
  container.innerHTML = `<p class="filter-empty">${t('common.loading')}</p>`;
  try {
    const { members } = await listSpaceMembers(current.id);
    if (!wanted()) return;
    const manager = current.role === 'manager';
    container.innerHTML = members.map((member) => {
      const name = escapeHtml(member.display_name || member.username);
      // A manager edits everyone but themselves here; stepping down or
      // leaving goes through "Sair do grupo" and the last-manager rule.
      const controls = manager && !member.is_you
        ? `<select data-member-role="${member.user_id}" aria-label="${t('spaces.role_of', { name })}">
             ${Object.entries(ROLE_LABELS).map(([value, label]) =>
               `<option value="${value}"${value === member.role ? ' selected' : ''}>${t(label)}</option>`).join('')}
           </select>
           <button class="btn btn-subtle" type="button" data-member-remove="${member.user_id}"
             data-member-name="${name}">${t('common.remove')}</button>`
        : `<span class="space-role">${roleLabel(member.role)}${member.is_you ? ` · ${t('spaces.you')}` : ''}</span>`;
      return `<div class="space-row">
        <span><b>${name}</b><small>${escapeHtml(member.username)}</small></span>
        <span class="space-member-controls">${controls}</span>
      </div>`;
    }).join('');
  } catch (error) {
    if (!wanted()) return;
    container.innerHTML = `<p class="danger-text">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  }
}

async function setRole(select) {
  try {
    await changeSpaceMemberRole(current.id, select.dataset.memberRole, select.value);
    toast(t('spaces.role_updated'), 'success');
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
  loadMembers();
}

async function removeMember(button) {
  const name = button.dataset.memberName;
  const ok = await confirmModal(
    t('spaces.member_remove_confirm', { name }),
    { kicker: current.name, title: t('spaces.member_remove_title', { name }), confirmLabel: t('common.remove'), danger: true },
  );
  if (!ok) return;
  try {
    await removeSpaceMember(current.id, button.dataset.memberRemove);
    toast(t('spaces.member_removed', { name, space: current.name }), 'success');
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
  loadMembers();
}

async function leave() {
  const ok = await confirmModal(
    t('spaces.leave_confirm'),
    { kicker: current.name, title: t('spaces.leave_title'), confirmLabel: t('devices.sign_out'), danger: true },
  );
  if (!ok) return;
  try {
    const { members } = await listSpaceMembers(current.id);
    const me = members.find((member) => member.is_you);
    await removeSpaceMember(current.id, me.user_id);
    toast(t('spaces.left', { name: current.name }), 'success');
    showList();
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
}

async function invite(event) {
  event.preventDefault();
  const username = $('space-invite-username').value.trim();
  if (!username) return;
  try {
    await addSpaceMember(current.id, username, $('space-invite-role').value);
    $('space-invite-username').value = '';
    toast(t('spaces.member_added', { name: username, space: current.name }), 'success');
    loadMembers();
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
}

// ── Trash ───────────────────────────────────────────────────────────────

let loadingTrash = false;

async function loadTrash(reset) {
  if (loadingTrash && !reset) return;
  loadingTrash = true;
  const wanted = newest('trash');
  const container = $('space-trash');
  const moreBtn = $('space-trash-more');
  if (moreBtn) moreBtn.disabled = true;
  $('space-trash-hint').textContent = current.role === 'manager'
    ? tn('spaces.trash_hint_manager', current.trashDays)
    : tn('spaces.trash_hint', current.trashDays);
  if (reset) {
    trashCursor = null;
    container.innerHTML = `<p class="filter-empty">${t('common.loading')}</p>`;
  }
  try {
    const page = await listSpaceTrash(current.id, { before: trashCursor });
    if (!wanted()) return;
    const rows = page.items.map((item) => `
      <div class="space-row" data-space-trashed="${item.id}">
        <span><b>${escapeHtml(item.name)}</b>
          <small>${t('spaces.trashed_dates', { removed: formatDate(item.removed_at), purge: formatDate(item.purge_after) })}</small></span>
        <button class="btn btn-subtle" type="button" data-space-restore="${item.id}">${t('trash.restore')}</button>
      </div>`).join('');
    if (reset) container.innerHTML = rows || `<p class="filter-empty">${t('trash.empty')}</p>`;
    else container.insertAdjacentHTML('beforeend', rows);
    trashCursor = page.next_before;
    moreBtn.hidden = !trashCursor;
  } catch (error) {
    if (!wanted()) return;
    container.innerHTML = `<p class="danger-text">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  } finally {
    if (wanted()) {
      loadingTrash = false;
      if (moreBtn) moreBtn.disabled = false;
    }
  }
}

async function restore(itemId) {
  try {
    await restoreSpaceItem(current.id, itemId);
    document.querySelector(`[data-space-trashed="${itemId}"]`)?.remove();
    if (!$('space-trash').querySelector('.space-row')) {
      $('space-trash').innerHTML = `<p class="filter-empty">${t('trash.empty')}</p>`;
    }
    toast(t('spaces.restored'), 'success');
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
}

// ── Sending a selection from the private library ────────────────────────

/** Ask which space, then send each private item to it. */
export async function chooseSpaceFor(dbIds) {
  let spaces;
  try {
    spaces = (await listSpaces()).spaces.filter((space) => CAN_ADD.has(space.role));
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
    return false;
  }
  if (!spaces.length) {
    openModal({
      kicker: t('spaces.kicker'), title: t('spaces.none_available'),
      body: `<p>${t('spaces.none_available_html')}</p>`,
      actions: [{ label: t('common.close'), primary: true }],
    });
    return false;
  }
  return new Promise((resolve) => {
    const modal = openModal({
      kicker: t('spaces.kicker'),
      title: tn('spaces.send_title', dbIds.length),
      body: `<p class="section-hint">${t('spaces.send_hint')}</p>`
        + spaces.map((space) => `<button class="collection-choice" type="button" data-choose-space="${space.id}">
            <strong>${escapeHtml(space.name)}</strong><span>${roleLabel(space.role)}</span></button>`).join(''),
      onCancel: () => resolve(false),
    });
    modal.body.addEventListener('click', async (event) => {
      const button = event.target.closest('[data-choose-space]');
      if (!button) return;
      const space = spaces.find((item) => String(item.id) === button.dataset.chooseSpace);
      modal.close();
      resolve(await sendItems(space, dbIds));
    });
  });
}

async function sendItems(space, dbIds) {
  let added = 0;
  let already = 0;
  for (const dbId of dbIds) {
    try {
      const result = await addSpaceItem(space.id, dbId);
      if (result.created) added += 1; else already += 1;
    } catch (error) {
      toast(t('spaces.send_stopped', { done: added + already, total: dbIds.length, message: error.message }), 'error');
      return added > 0;
    }
  }
  toast(tn('spaces.sent', added, { name: space.name })
    + (already ? `, ${tn('spaces.already_there', already)}` : '') + '.', 'success');
  return true;
}

// ── Wiring ──────────────────────────────────────────────────────────────

export function initSpaces() {
  if (!initialized) {
    initialized = true;
    $('btn-new-space').addEventListener('click', newSpace);
    $('space-back').addEventListener('click', showList);
    $('space-more').addEventListener('click', () => loadItems(false));
    $('space-trash-more').addEventListener('click', () => loadTrash(false));
    $('space-invite').addEventListener('submit', invite);
    $('space-leave').addEventListener('click', leave);
    $('space-search').addEventListener('submit', search);
    $('space-search-clear').addEventListener('click', clearSearch);
    $('space-album-new').addEventListener('click', async () => { if (await newAlbum()) showAlbums(); });
    $('space-album-back').addEventListener('click', showAlbums);
    $('space-album-rename').addEventListener('click', renameAlbum);
    $('space-album-delete').addEventListener('click', deleteAlbum);
    $('space-album-more').addEventListener('click', () => loadAlbumItems(false));
    $('space-members').addEventListener('change', (event) => {
      const select = event.target.closest('[data-member-role]');
      if (select) setRole(select);
    });
    $('tab-spaces').addEventListener('click', (event) => {
      const open = event.target.closest('[data-open-space]');
      if (open) return openSpace(open.dataset.openSpace);
      const tab = event.target.closest('[data-space-view]');
      if (tab) return showPanel(tab.dataset.spaceView);
      const save = event.target.closest('[data-space-save]');
      if (save) return saveItem(save.dataset.spaceSave, save);
      const remove = event.target.closest('[data-space-remove]');
      if (remove) return removeItem(remove.dataset.spaceRemove);
      const openA = event.target.closest('[data-open-album]');
      if (openA) {
        const albums = JSON.parse($('space-albums').dataset.albums || '[]');
        const entry = albums.find((a) => String(a.id) === openA.dataset.openAlbum);
        return entry ? openAlbum(entry) : null;
      }
      const pick = event.target.closest('[data-album-pick]');
      if (pick) return pickAlbum(pick.dataset.albumPick);
      const dropA = event.target.closest('[data-album-drop]');
      if (dropA) return dropFromAlbum(dropA.dataset.albumDrop);
      const drop = event.target.closest('[data-member-remove]');
      if (drop) return removeMember(drop);
      const back = event.target.closest('[data-space-restore]');
      if (back) return restore(back.dataset.spaceRestore);
      return null;
    });
  }
  if (current) openSpace(current.id);
  else showList();
}
