/* ── Iris trash of the private library ──────────────────────────────────────
   What was moved to the trash stays here, restorable, until its date; then
   the server deletes the original. Restoring brings the photo back with its
   albums, description and faces. */

import { escapeHtml, listTrash, restoreTrash } from './api.js?v=65';
import { toast } from './ui.js?v=14';
const { t, tn } = window.irisI18n;

let initialized = false;
let cursor = null;
const selected = new Set();

const $ = (id) => document.getElementById(id);

function formatDate(iso) {
  return iso ? new Date(iso).toLocaleDateString(window.irisI18n.locale(), { dateStyle: 'medium' }) : '';
}

function card(item) {
  const name = escapeHtml(item.name);
  const media = item.thumbnail_url
    ? `<img src="${escapeHtml(item.thumbnail_url)}" loading="lazy" alt="${name}">`
    : `<div class="placeholder-card"><span class="icon"><svg class="ico ico-em" aria-hidden="true"><use href="#i-photos"/></svg></span><span>${t('trash.no_file')}</span></div>`;
  return `<div class="media-card" data-trash-item="${item.id}">
    <div class="media-card-img">${media}
      <input type="checkbox" class="media-checkbox" data-trash-select="${item.id}"
        aria-label="${t('common.select_named', { name })}"${selected.has(item.id) ? ' checked' : ''}>
    </div>
    <div class="media-card-body">
      <div class="caption" title="${name}">${name}</div>
      <div class="space-item-author">${t('trash.purged_on', { date: formatDate(item.purge_after) })}</div>
      <div class="actions">
        <button class="btn" type="button" data-trash-restore="${item.id}">${t('trash.restore')}</button>
      </div>
    </div>
  </div>`;
}

let loading = false;

async function load(reset) {
  if (loading && !reset) return;
  loading = true;
  const grid = $('trash-items');
  const moreBtn = $('trash-more');
  if (moreBtn) moreBtn.disabled = true;
  if (reset) {
    cursor = null;
    selected.clear();
    grid.innerHTML = `<p class="filter-empty">${t('common.loading')}</p>`;
  }
  try {
    const page = await listTrash({ before: cursor });
    $('trash-hint').textContent = tn('trash.hint', page.trash_days);
    if (reset) grid.innerHTML = '';
    grid.insertAdjacentHTML('beforeend', page.items.map(card).join(''));
    if (reset && !page.items.length) {
      grid.innerHTML = `<div class="empty-state"><span class="empty-state-icon"><svg class="ico" aria-hidden="true"><use href="#i-trash"/></svg></span>
        <p>${t('trash.empty')}</p></div>`;
    }
    cursor = page.next_before;
    moreBtn.hidden = !cursor;
  } catch (error) {
    grid.innerHTML = `<p class="danger-text">${escapeHtml(t('common.error', { message: error.message }))}</p>`;
  } finally {
    loading = false;
    if (moreBtn) moreBtn.disabled = false;
  }
  syncSelection();
}

function syncSelection() {
  const button = $('trash-restore-selected');
  button.disabled = selected.size === 0;
  button.textContent = selected.size ? tn('trash.restore_n', selected.size) : t('trash.restore_selected');
}

async function restore(ids) {
  try {
    const result = await restoreTrash(ids);
    for (const id of result.restored) {
      document.querySelector(`[data-trash-item="${id}"]`)?.remove();
      selected.delete(id);
    }
    if (result.restored.length) {
      toast(tn('trash.restored', result.restored.length), 'success');
      // The gallery and home page cached the old catalogue.
      window.dispatchEvent(new CustomEvent('iris:library-changed'));
    }
    if (result.conflicts.length) {
      toast(tn('trash.conflicts', result.conflicts.length), 'error');
    }
    if (!$('trash-items').querySelector('[data-trash-item]')) load(true);
  } catch (error) {
    toast(t('common.error', { message: error.message }), 'error');
  }
  syncSelection();
}

export function initTrash() {
  if (!initialized) {
    initialized = true;
    $('trash-more').addEventListener('click', () => load(false));
    $('trash-restore-selected').addEventListener('click', () => restore([...selected]));
    $('trash-items').addEventListener('click', (event) => {
      const button = event.target.closest('[data-trash-restore]');
      if (button) restore([Number(button.dataset.trashRestore)]);
    });
    $('trash-items').addEventListener('change', (event) => {
      const box = event.target.closest('[data-trash-select]');
      if (!box) return;
      const id = Number(box.dataset.trashSelect);
      if (box.checked) selected.add(id); else selected.delete(id);
      syncSelection();
    });
  }
  load(true);
}
