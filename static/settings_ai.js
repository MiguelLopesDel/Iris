/* ── Settings: side navigation, the account's AI choice, the admin AI panel ──
   The settings page is one long column of cards grouped as Minha conta,
   Biblioteca and Administração; the side navigation jumps between them
   without touching the URL hash (which picks the app's tab). */

import {
  escapeHtml, forgetMyAi, forgetWorkerResults, getAdminAi, getMyAi, getMyWorkers, redoMyFaces, setMyAi, setMyAiPaused,
  setMyFaces, setMyWorkerPaused, setWorkerPaused,
} from './api.js?v=63';
import { confirmModal, toast } from './ui.js?v=14';
const { t, tn } = window.irisI18n;

// ── Navigation ────────────────────────────────────────────────────────────

let navBound = false;

/* Links whose card is hidden (not an administrator, no local install) go too,
   and so does a group title left with no links under it. */
export function syncSettingsNav() {
  const nav = document.querySelector('.settings-nav');
  if (!nav) return;
  nav.querySelectorAll('a[data-nav-for]').forEach((link) => {
    const target = document.getElementById(link.dataset.navFor);
    link.hidden = !target || target.hidden;
  });
  let title = null;
  let anyVisible = false;
  const close = () => { if (title) title.hidden = !anyVisible; };
  for (const element of nav.children) {
    if (element.classList.contains('settings-nav-group')) {
      close();
      title = element;
      anyVisible = false;
    } else if (!element.hidden) {
      anyVisible = true;
    }
  }
  close();
  // The page's own "Administração" heading follows the navigation's.
  const adminHeading = document.querySelector('[data-group-title="admin"]');
  const adminNav = nav.querySelector('[data-nav-group="admin"]');
  if (adminHeading && adminNav) adminHeading.hidden = adminNav.hidden;
  bindSettingsNav();
}

/** The section links work from the first moment, before the server answers. */
export function bindSettingsNav() {
  const nav = document.querySelector('.settings-nav');
  if (nav && !navBound) bindNav(nav);
}

function bindNav(nav) {
  navBound = true;
  nav.addEventListener('click', (event) => {
    const link = event.target.closest('a[data-nav-for]');
    if (!link) return;
    event.preventDefault();  // the hash belongs to the app's tabs
    document.getElementById(link.dataset.navFor)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    setCurrent(link.dataset.navFor);
  });
  const observer = new IntersectionObserver((entries) => {
    const visible = entries.filter((entry) => entry.isIntersecting)
      .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top)[0];
    if (visible) setCurrent(visible.target.id);
  }, { rootMargin: '-20% 0px -70% 0px' });
  nav.querySelectorAll('a[data-nav-for]').forEach((link) => {
    const target = document.getElementById(link.dataset.navFor);
    if (target) observer.observe(target);
  });
}

function setCurrent(id) {
  document.querySelectorAll('.settings-nav a[data-nav-for]').forEach((link) => {
    link.classList.toggle('is-current', link.dataset.navFor === id);
  });
}

// ── The account's choice ──────────────────────────────────────────────────

const WHERE = {
  server: 'ai.where_server',
  worker: 'ai.where_worker',
  off: 'ai.where_off',
};

function number(value) {
  return Number(value || 0).toLocaleString(window.irisI18n.locale());
}

function renderMyAi(state) {
  document.getElementById('my-ai-enabled').checked = !!state.enabled;
  document.getElementById('my-ai-where').textContent = state.enabled
    ? (WHERE[state.mode] ? t(WHERE[state.mode]) : '')
    : t('ai.my_off');
  const analysed = Math.max(0, (state.items || 0) - (state.without_ai || 0));
  document.getElementById('my-ai-counts').textContent = state.items
    ? t('ai.analysed', { done: number(analysed), total: number(state.items) })
    : '';
  const faces = document.getElementById('my-ai-faces');
  faces.checked = state.faces !== false;
  faces.disabled = !state.enabled;
  document.getElementById('my-ai-faces-redo').disabled = state.faces === false;
  const paused = document.getElementById('my-ai-paused');
  paused.checked = !!state.paused;
  paused.disabled = !state.enabled;
  const note = document.getElementById('my-ai-pause-note');
  const waiting = number(state.without_ai);
  note.hidden = !(state.enabled && (state.paused || state.instance_paused));
  note.textContent = state.paused
    ? t('ai.paused_waiting', { count: waiting })
    : t('ai.admin_paused_waiting', { count: waiting });
}

async function renderMyWorkers() {
  const list = document.getElementById('my-ai-workers');
  const note = document.getElementById('my-ai-workers-note');
  let state;
  try {
    state = await getMyWorkers();
  } catch {
    document.getElementById('my-ai-workers-box').hidden = true;
    return;
  }
  document.getElementById('my-ai-workers-box').hidden = false;
  document.getElementById('my-ai-worker-login').textContent =
    `python desktop/iris_ai_worker.py login ${window.location.origin}`; // i18n-ignore: a shell command
  document.getElementById('my-ai-workers-steps').hidden = !state.accepted;
  note.textContent = state.accepted
    ? t('ai.own_worker_note')
    : t('ai.own_worker_refused');
  list.innerHTML = state.workers.map((worker) => `
    <li class="device-row">
      <span class="device-name">${escapeHtml(worker.name)}
        <span class="device-badge">${t(worker.paused ? 'ai.worker_paused' : worker.active ? 'ai.worker_working' : 'ai.worker_idle')}</span></span>
      <span class="device-meta">${escapeHtml(t('devices.seen', { when: when(worker.last_seen_at) }))}
        ${worker.done ? ` · ${t('ai.done_since_start', { count: number(worker.done) })}` : ''}</span>
      <button type="button" class="btn btn-subtle" data-my-worker="${escapeHtml(worker.id)}"
        data-paused="${worker.paused ? '1' : ''}">${t(worker.paused ? 'ai.resume' : 'ai.pause')}</button>
    </li>`).join('');
}

let myAiBound = false;

export async function loadMyAi() {
  const card = document.getElementById('my-ai');
  if (!card) return;
  try {
    renderMyAi(await getMyAi());
    card.hidden = false;
    renderMyWorkers();
  } catch {
    card.hidden = true;
  }
  syncSettingsNav();
  if (myAiBound) return;
  myAiBound = true;
  const status = document.getElementById('my-ai-status');
  document.getElementById('my-ai-enabled').addEventListener('change', async (event) => {
    const enabled = event.target.checked;
    status.textContent = t('common.saving');
    try {
      renderMyAi(await setMyAi(enabled));
      status.textContent = t(enabled ? 'ai.on_saved' : 'ai.off_saved');
    } catch (error) {
      event.target.checked = !enabled;
      status.textContent = t('common.error', { message: error.message });
    }
  });
  document.getElementById('my-ai-workers').addEventListener('click', async (event) => {
    const button = event.target.closest('[data-my-worker]');
    if (!button) return;
    button.disabled = true;
    try {
      await setMyWorkerPaused(button.dataset.myWorker, !button.dataset.paused);
      await renderMyWorkers();
    } catch (error) {
      button.disabled = false;
      status.textContent = t('common.error', { message: error.message });
    }
  });
  document.getElementById('my-ai-faces').addEventListener('change', async (event) => {
    const enabled = event.target.checked;
    let erase = false;
    if (!enabled) {
      erase = await confirmModal(
        t('ai.faces_off_confirm'),
        { kicker: t('ai.privacy'), title: t('ai.faces_off_title'), confirmLabel: t('ai.erase_too'), cancelLabel: t('ai.only_turn_off'), danger: true },
      );
    }
    status.textContent = t('common.saving');
    try {
      const state = await setMyFaces(enabled, erase);
      renderMyAi(state);
      status.textContent = enabled
        ? t('ai.faces_on_saved')
        : erase ? t('ai.faces_erased', { count: number(state.erased) }) : t('ai.faces_off_kept');
    } catch (error) {
      event.target.checked = !enabled;
      status.textContent = t('common.error', { message: error.message });
    }
  });
  document.getElementById('my-ai-paused').addEventListener('change', async (event) => {
    const paused = event.target.checked;
    status.textContent = t('common.saving');
    try {
      renderMyAi(await setMyAiPaused(paused));
      status.textContent = t(paused ? 'ai.paused_saved' : 'ai.resumed');
    } catch (error) {
      event.target.checked = !paused;
      status.textContent = t('common.error', { message: error.message });
    }
  });
  document.getElementById('my-ai-faces-redo').addEventListener('click', async () => {
    status.textContent = t('ai.requesting');
    try {
      const { items } = await redoMyFaces();
      status.textContent = t('ai.faces_redo', { count: number(items) });
    } catch (error) {
      status.textContent = t('common.error', { message: error.message });
    }
  });
  document.getElementById('my-ai-forget').addEventListener('click', async () => {
    const ok = await confirmModal(
      t('ai.forget_confirm'),
      { kicker: t('ai.privacy'), title: t('ai.forget_title'), confirmLabel: t('common.erase'), danger: true },
    );
    if (!ok) return;
    status.textContent = t('ai.erasing');
    try {
      const state = await forgetMyAi();
      renderMyAi(state);
      status.textContent = t('ai.forgotten', { count: number(state.forgotten) });
      toast(t('ai.forgotten_toast'), 'success');
    } catch (error) {
      status.textContent = t('common.error', { message: error.message });
    }
  });
}

// ── The administrator's panel ─────────────────────────────────────────────

/* The mode is a hidden input the settings form saves; the cards drive it. */
export function syncAiModeCards() {
  const input = document.querySelector('#ai-settings [data-setting="ai_processing"]');
  if (!input) return;
  document.querySelectorAll('#ai-settings [data-ai-mode]').forEach((card) => {
    card.setAttribute('aria-pressed', String(card.dataset.aiMode === input.value));
  });
}

function bindModeCards() {
  const section = document.getElementById('ai-settings');
  if (!section || section.dataset.bound) return;
  section.dataset.bound = 'true';
  section.addEventListener('click', (event) => {
    const card = event.target.closest('[data-ai-mode]');
    if (!card) return;
    section.querySelector('[data-setting="ai_processing"]').value = card.dataset.aiMode;
    syncAiModeCards();
  });
}

function when(iso) {
  if (!iso) return t('ai.never');
  return new Date(iso).toLocaleString(window.irisI18n.locale(), { dateStyle: 'short', timeStyle: 'short' });
}

function renderWorkers(workers) {
  const list = document.getElementById('ai-workers');
  if (!workers.length) {
    list.innerHTML = `<li class="device-meta">${t('ai.no_workers')}</li>`;
    return;
  }
  list.innerHTML = workers.map((worker) => `
    <li class="device-row">
      <span class="device-name">${escapeHtml(worker.name)}
        <span class="device-badge">${t(worker.paused ? 'ai.worker_paused' : worker.active ? 'ai.worker_working' : 'ai.worker_idle')}</span></span>
      <span class="device-meta">${escapeHtml(t('ai.worker_account', { account: worker.account }))} · ${escapeHtml(t('devices.seen', { when: when(worker.last_seen_at) }))}
        ${worker.done ? ` · ${t('ai.done_since_start_rate', { count: number(worker.done), rate: number(worker.per_hour) })}` : ''}
        ${worker.failed ? ` · ${t('ai.failed_count', { count: number(worker.failed) })}` : ''}</span>
      <span class="device-actions">
        <button type="button" class="btn btn-subtle" data-pause-worker="${escapeHtml(worker.id)}"
          data-paused="${worker.paused ? '1' : ''}">${t(worker.paused ? 'ai.resume' : 'ai.pause')}</button>
        <button type="button" class="btn btn-subtle btn-danger" data-forget-worker="${escapeHtml(worker.id)}"
          data-worker-name="${escapeHtml(worker.name)}">${t('ai.forget_worker')}</button>
      </span>
    </li>`).join('');
}

function bindWorkerActions() {
  const list = document.getElementById('ai-workers');
  if (list.dataset.bound) return;
  list.dataset.bound = '1';
  list.addEventListener('click', async (event) => {
    const pause = event.target.closest('[data-pause-worker]');
    if (pause) {
      pause.disabled = true;
      try {
        await setWorkerPaused(pause.dataset.pauseWorker, !pause.dataset.paused);
        await loadAdminAi();
      } catch (error) {
        pause.disabled = false;
        toast(t('common.error', { message: error.message }), 'error');
      }
      return;
    }
    const button = event.target.closest('[data-forget-worker]');
    if (!button) return;
    const ok = await confirmModal(
      t('ai.forget_worker_confirm', { name: button.dataset.workerName }),
      { kicker: t('ai.processing'), title: t('ai.forget_worker_title'), confirmLabel: t('common.erase'), danger: true },
    );
    if (!ok) return;
    button.disabled = true;
    try {
      const { cleared } = await forgetWorkerResults(button.dataset.forgetWorker);
      toast(t('ai.worker_forgotten', { count: number(cleared) }), 'success');
      await loadAdminAi();
    } catch (error) {
      button.disabled = false;
      toast(t('common.error', { message: error.message }), 'error');
    }
  });
}

function renderAccounts(accounts) {
  const rows = accounts.map((account) => `
    <tr>
      <td>${escapeHtml(account.display_name || account.username)}</td>
      <td>${account.ai_enabled ? t('ai.account_on') : `<span class="danger-text">${t('ai.account_off')}</span>`}</td>
      <td>${number(account.items)}</td>
      <td>${number(account.without_ai)}</td>
    </tr>`).join('');
  document.getElementById('ai-accounts').innerHTML = `
    <table class="ai-accounts-table">
      <thead><tr><th>${t('ai.col_account')}</th><th>${t('ai.col_analysis')}</th><th>${t('ai.col_items')}</th><th>${t('ai.col_without_ai')}</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
}

function renderMigration(state) {
  const box = document.getElementById('ai-migration');
  if (!state.model_next) {
    box.hidden = true;
    return;
  }
  const total = state.accounts.reduce((sum, a) => sum + (a.ai_enabled ? a.items : 0), 0);
  const done = state.accounts.reduce((sum, a) => sum + (a.migrated || 0), 0);
  const switched = state.accounts.filter((a) => a.model === state.model_next).length;
  const percent = total ? Math.min(100, Math.round((done / total) * 100)) : 0;
  box.hidden = false;
  box.innerHTML = `
    <p class="system-hint">${t('ai.migration', { done: number(done), total: number(total), percent })}${switched ? ` · ${tn('ai.migration_switched', switched)}` : ''}. ${t('ai.migration_note')}</p>
    <div class="ai-progress" role="progressbar" aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100">
      <span style="width:${percent}%"></span>
    </div>
    <p><a href="/ai-preview" target="_blank" rel="noopener">${t('ai.compare_models')} ↗</a></p>`;
}

async function renderWorkerInstructions() {
  const command = `python desktop/iris_ai_worker.py login ${window.location.origin}`; // i18n-ignore: a shell command
  document.getElementById('ai-worker-login').textContent = command;
  try {
    const health = await fetch('/healthz').then((response) => response.json());
    document.getElementById('ai-identity-code').textContent = health.identity_code || '—';
  } catch {
    /* the code is also shown when pairing a phone */
  }
}

export async function loadAdminAi() {
  const section = document.getElementById('ai-settings');
  if (!section) return;
  bindModeCards();
  try {
    const state = await getAdminAi();
    section.hidden = false;
    document.getElementById('ai-server-warning').hidden = state.server_can_process;
    renderWorkers(state.workers);
    bindWorkerActions();
    renderAccounts(state.accounts);
    renderMigration(state);
    renderWorkerInstructions();
  } catch {
    section.hidden = true;
  }
  syncSettingsNav();
}
