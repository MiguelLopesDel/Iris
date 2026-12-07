/* ── Iris Pessoas module ────────────────────────────────────────────────────
   Agrupa rostos detectados em pessoas. Nomear, mesclar, remover e navegar as
   mídias de cada pessoa. As mídias abrem na Galeria (evento iris:person). */

import {
  clusterFaces,
  createPerson,
  deletePerson,
  escapeHtml,
  faceThumbUrl,
  listPersons,
  mergePersons,
  renamePerson,
} from './api.js?v=62';
import { confirmModal, openModal, promptModal, toast } from './ui.js?v=14';
const { t, tn } = window.irisI18n;

let _persons = [];
let _hiddenSingle = 0;
let _facesEnabled = true;
// People seen in one photo and never named are hidden until asked for.
let _showSingle = false;

export async function initPersons() {
  const container = document.getElementById('persons-list');
  if (!container) return;
  container.innerHTML = `<p class="filter-empty">${t('persons.loading')}</p>`;
  try {
    const data = await listPersons(_showSingle);
    _persons = data.persons || [];
    _hiddenSingle = data.hidden_single || 0;
    _facesEnabled = data.faces_enabled !== false;
    renderPersons();
  } catch (err) {
    container.innerHTML = `<p style="color:var(--accent);">${escapeHtml(t('common.error', { message: err.message }))}</p>`;
  }
  wireToolbar();
}

function wireToolbar() {
  const cluster = document.getElementById('persons-cluster');
  const recluster = document.getElementById('persons-recluster');
  if (cluster && cluster.dataset.initialized !== 'true') {
    cluster.dataset.initialized = 'true';
    cluster.addEventListener('click', () => runCluster(false));
  }
  if (recluster && recluster.dataset.initialized !== 'true') {
    recluster.dataset.initialized = 'true';
    recluster.addEventListener('click', async () => {
      const ok = await confirmModal(
        t('persons.recluster_confirm'),
        { kicker: t('persons.kicker'), title: t('persons.recluster_title'), confirmLabel: t('persons.recluster'), danger: true },
      );
      if (ok) runCluster(true);
    });
  }
}

async function runCluster(recluster) {
  const status = document.getElementById('persons-status');
  if (status) status.textContent = t(recluster ? 'persons.reclustering' : 'persons.clustering');
  try {
    const res = await clusterFaces(recluster);
    if (status) status.textContent = '';
    if (!res.persons && !res.assigned) {
      // Clicking and seeing nothing happen read as broken: say why.
      toast(window.__irisCapabilities?.face_search === false
        ? t('persons.nothing_no_ai')
        : t('persons.nothing_yet'), 'info');
    } else {
      toast(`${tn('persons.count', res.persons)} · ${tn('persons.assigned', res.assigned)}`, 'success');
    }
    await initPersons();
  } catch (err) {
    if (status) status.textContent = '';
    toast(t('persons.cluster_failed', { message: err.message }), 'error');
  }
}

function renderPersons() {
  const container = document.getElementById('persons-list');
  if (!_facesEnabled) {
    container.innerHTML = `<div class="empty-state"><span class="empty-state-icon">☻</span><p>${t('persons.off')}</p><small>${t('persons.off_hint')}</small></div>`;
    return;
  }
  if (!_persons.length) {
    container.innerHTML = '<div class="empty-state"><span class="empty-state-icon">☻</span><p>' + t('persons.none') + '</p><small>' + (window.__irisCapabilities?.face_search === false
      ? t('persons.none_no_ai')
      : t('persons.none_hint')) + '</small></div>';
    return;
  }
  const note = _showSingle
    ? `<p class="persons-hidden-note"><button type="button" class="btn btn-subtle" data-action="persons-single">${t('persons.hide_single')}</button></p>`
    : _hiddenSingle
      ? `<p class="persons-hidden-note">${tn('persons.hidden_single', _hiddenSingle)} <button type="button" class="btn btn-subtle" data-action="persons-single">${t('persons.show')}</button></p>`
      : '';
  container.innerHTML = _persons.map(renderPersonCard).join('') + note;
}

document.addEventListener('click', (event) => {
  if (!event.target.closest('[data-action="persons-single"]')) return;
  _showSingle = !_showSingle;
  initPersons();
});

function personCover(p) {
  if (p.cover_face_id) return `<img src="${faceThumbUrl(p.cover_face_id)}" alt="" loading="lazy">`;
  // Marked only by hand: no face of theirs, so one of their photos.
  if (p.cover_thumbnail_url) return `<img src="${escapeHtml(p.cover_thumbnail_url)}" alt="" loading="lazy">`;
  return '<div class="person-cover-empty">?</div>';
}

/**
 * Asks which person to mark (or a new name) and returns their id, or null.
 * Everyone is offered, people seen once included: marking is how they grow.
 */
export async function choosePersonToMark(title = t('persons.who_is_here')) {
  let persons = [];
  try {
    persons = (await listPersons(true)).persons || [];
  } catch (err) {
    toast(t('persons.list_failed', { message: err.message }), 'error');
    return null;
  }
  const choice = await pickPersonModal({ persons, title, allowCreate: true });
  if (!choice) return null;
  if (choice.personId != null) return choice.personId;
  const created = await createPerson(choice.createName);
  return created.person_id;
}

function renderPersonCard(p) {
  const name = p.name ? escapeHtml(p.name) : `<em>${t('persons.unnamed')}</em>`;
  return `<article class="person-card" data-person-id="${p.id}">
    <button class="person-cover" data-action="person-open" data-person-id="${p.id}" title="${t('persons.view_media')}">
      ${personCover(p)}
    </button>
    <div class="person-card-body">
      <div class="person-name" data-action="person-open" data-person-id="${p.id}">${name}</div>
      <div class="person-meta">${tn('common.media', p.media_count || 0)} · ${tn('persons.faces', p.face_count || 0)}</div>
      <div class="person-actions">
        <button class="btn btn-subtle" data-action="person-rename" data-person-id="${p.id}">${t('common.rename')}</button>
        <button class="btn btn-subtle" data-action="person-merge" data-person-id="${p.id}">${t('persons.merge')}</button>
        <button class="btn btn-subtle" data-action="person-delete" data-person-id="${p.id}">${t('common.remove')}</button>
      </div>
    </div>
  </article>`;
}

/** Visual person picker. Resolves `{ personId }`, `{ createName }` (when
    `allowCreate` and the user typed a new name) or `null` on cancel. */
export function pickPersonModal({ persons, kicker = t('persons.kicker'), title = t('persons.choose'), allowCreate = false }) {
  return new Promise((resolve) => {
    const body = document.createElement('div');
    const grid = document.createElement('div');
    grid.className = 'person-pick-grid';
    for (const p of persons) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'person-pick';
      btn.innerHTML = `${personCover(p)}
        <span class="person-pick-name">${p.name ? escapeHtml(p.name) : `<em>${t('persons.unnamed')}</em>`}</span>
        <span class="person-pick-meta">${tn('common.media', p.media_count || 0)}</span>`;
      btn.addEventListener('click', () => {
        modal.close();
        resolve({ personId: p.id });
      });
      grid.appendChild(btn);
    }
    if (!persons.length) {
      grid.innerHTML = `<p class="filter-empty">${t('persons.none')}</p>`;
    }
    body.appendChild(grid);

    if (allowCreate) {
      const form = document.createElement('form');
      form.className = 'person-pick-create';
      form.innerHTML = `
        <input type="text" placeholder="${t('persons.create_placeholder')}" autocomplete="off">
        <button class="btn btn-primary" type="submit">${t('common.create')}</button>`;
      form.addEventListener('submit', (e) => {
        e.preventDefault();
        const name = form.querySelector('input').value.trim();
        if (!name) return;
        modal.close();
        resolve({ createName: name });
      });
      body.appendChild(form);
    }

    const modal = openModal({
      kicker,
      title,
      body,
      onCancel: () => resolve(null),
    });
  });
}

document.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-action^="person-"]');
  if (!btn) return;
  const id = parseInt(btn.dataset.personId);
  if (isNaN(id)) return;
  const action = btn.dataset.action;

  if (action === 'person-open') {
    window.dispatchEvent(new CustomEvent('iris:person', { detail: { personId: id } }));
    return;
  }
  if (action === 'person-rename') {
    const current = _persons.find(p => p.id === id);
    const name = await promptModal({
      kicker: t('persons.kicker'),
      title: t('persons.name_title'),
      label: t('albums.name'),
      value: (current && current.name) || '',
      placeholder: t('persons.name_example'),
    });
    if (name === null) return;
    try {
      await renamePerson(id, name.trim());
      toast(name.trim() ? t('persons.named', { name: name.trim() }) : t('persons.name_removed'), 'success');
      await initPersons();
    } catch (err) {
      toast(t('persons.rename_failed', { message: err.message }), 'error');
    }
    return;
  }
  if (action === 'person-delete') {
    const ok = await confirmModal(
      t('persons.remove_confirm'),
      { kicker: t('persons.kicker'), title: t('persons.remove_title'), confirmLabel: t('common.remove'), danger: true },
    );
    if (!ok) return;
    try {
      await deletePerson(id);
      toast(t('persons.removed'), 'success');
      await initPersons();
    } catch (err) {
      toast(t('persons.remove_failed', { message: err.message }), 'error');
    }
    return;
  }
  if (action === 'person-merge') {
    const source = _persons.find(p => p.id === id);
    const others = _persons.filter(p => p.id !== id);
    if (!others.length) {
      toast(t('persons.no_merge_target'), 'info');
      return;
    }
    const choice = await pickPersonModal({
      persons: others,
      title: t('persons.merge_title', { name: (source && source.name) || t('persons.unnamed') }),
    });
    if (!choice) return;
    try {
      await mergePersons(id, choice.personId);
      toast(t('persons.merged'), 'success');
      await initPersons();
    } catch (err) {
      toast(t('persons.merge_failed', { message: err.message }), 'error');
    }
    return;
  }
});
