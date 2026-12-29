/* ── Settings: side navigation, the account's AI choice, the admin AI panel ──
   The settings are pages of cards (Geral, Backup e dispositivos, Biblioteca, IA e
   busca, and for administrators Contas e grupos and Servidor); the side navigation
   shows one page at a time without touching the URL hash (which picks the app's tab),
   and its search looks through every page. */

import {
  escapeHtml, finishMigration, forgetMyAi, forgetWorkerResults, getAdminAi, getMyAi, getMyWorkers, redoMyFaces,
  retryFailedAi, setAnnotationLanguage, setMyAi, unloadSearchModel, setMyAiPaused, setMyFaces, setMyWorkerPaused,
  setWorkerPaused,
} from './api.js?v=76';
import { confirmModal, toast } from './ui.js?v=21';
const { t, tn } = window.irisI18n;

// ── Navigation ────────────────────────────────────────────────────────────

let navBound = false;
let currentPage = sessionStorage.getItem('iris.settingsPage') || 'general';

// Another part of the app opening a settings card (Importar, Atualizações…) asks for its page.
document.addEventListener('iris:settings-page', (event) => showSettingsPage(event.detail));

const pageCards = (page) => document.querySelectorAll(`.settings-content [data-settings-page="${page}"]`);

/* A page shows in the navigation while one of its cards is allowed (not an
   administrator, no local install: the card stays hidden and so does a page left empty). */
export function syncSettingsNav() {
  const nav = document.querySelector('.settings-nav');
  if (!nav) return;
  nav.querySelectorAll('a[data-page]').forEach((link) => {
    link.hidden = ![...pageCards(link.dataset.page)].some((card) => !card.hidden);
  });
  bindSettingsNav();
  showSettingsPage(currentPage);
}

/** The pages work from the first moment, before the server answers. */
export function bindSettingsNav() {
  const nav = document.querySelector('.settings-nav');
  if (!nav || navBound) return;
  navBound = true;
  nav.addEventListener('click', (event) => {
    const link = event.target.closest('a[data-page]');
    if (!link) return;
    event.preventDefault();  // the hash belongs to the app's tabs
    document.getElementById('settings-search').value = '';
    showSettingsPage(link.dataset.page);
    window.scrollTo({ top: 0 });
  });
  document.getElementById('settings-search').addEventListener('input', (event) => {
    searchSettings(event.target.value);
  });
  showSettingsPage(currentPage);
}

/** One page at a time. A page not shown yet (its cards wait for the server) is remembered
    and shown once it is; meanwhile the first page that is shown stands in. */
export function showSettingsPage(page = currentPage) {
  currentPage = page;
  sessionStorage.setItem('iris.settingsPage', currentPage);
  const links = [...document.querySelectorAll('.settings-nav a[data-page]')];
  const link = links.find((item) => item.dataset.page === page && !item.hidden)
    || links.find((item) => !item.hidden) || links[0];
  if (!link) return;
  links.forEach((item) => item.classList.toggle('is-current', item === link));
  document.querySelectorAll('.settings-content [data-settings-page]').forEach((card) => {
    card.classList.toggle('is-off-page', card.dataset.settingsPage !== link.dataset.page);
    card.classList.remove('is-match');
  });
  document.querySelector('.settings-layout')?.classList.remove('is-searching');
  document.getElementById('settings-no-match').hidden = true;
  document.getElementById('settings-page-title').textContent = link.textContent.trim();
}

const fold = (text) => text.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();

/* Searching looks through every page: the cards whose text holds every word stay. */
function searchSettings(query) {
  const words = fold(query).split(/\s+/).filter(Boolean);
  if (!words.length) {
    showSettingsPage(currentPage);
    return;
  }
  document.querySelector('.settings-layout').classList.add('is-searching');
  let found = 0;
  document.querySelectorAll('.settings-content [data-settings-page]').forEach((card) => {
    const text = fold(card.textContent);
    const match = !card.hidden && words.every((word) => text.includes(word));
    card.classList.toggle('is-match', match);
    if (match) found += 1;
  });
  const empty = document.getElementById('settings-no-match');
  empty.hidden = found > 0;
  empty.textContent = t('settings.no_match', { query: query.trim() });
  document.getElementById('settings-page-title').textContent = t('settings.search');
}

// ── The account's choice ──────────────────────────────────────────────────

const WHERE = {
  server: 'ai.where_server',
  worker: 'ai.where_worker',
  auto: 'ai.where_auto',
  off: 'ai.where_off',
};

function number(value) {
  return Number(value || 0).toLocaleString(window.irisI18n.locale());
}

function languageName(code) {
  try {
    const name = new Intl.DisplayNames([window.irisI18n.locale()], { type: 'language' }).of(code);
    return name ? name.charAt(0).toUpperCase() + name.slice(1) : code;
  } catch {
    return code;
  }
}

function renderAnnotationLanguage(annotations) {
  const select = document.getElementById('my-ai-annotation-language');
  const progress = document.getElementById('my-ai-annotation-progress');
  if (!select || !annotations) return;
  const kept = annotations.language === 'en' ? 'off' : annotations.language;
  const codes = [...annotations.languages];
  if (kept !== 'off' && !codes.includes(kept)) codes.push(kept);
  select.innerHTML = [`<option value="off">${escapeHtml(t('ai.annotation_language_off'))}</option>`,
    ...codes.map((code) => `<option value="${escapeHtml(code)}">${escapeHtml(languageName(code))}</option>`)].join('');
  select.value = kept;
  const synonyms = document.getElementById('my-ai-synonyms-progress');
  synonyms.hidden = !annotations.synonyms?.on;
  if (annotations.synonyms?.on) {
    synonyms.textContent = annotations.synonyms.pending > 0 || !annotations.synonyms.done
      ? t('ai.synonyms_preparing', { done: number(annotations.synonyms.done), pending: number(annotations.synonyms.pending) })
      : t('ai.synonyms_ready');
  }
  if (kept === 'off') progress.textContent = t('ai.annotation_language_kept');
  else if (!annotations.available) progress.textContent = t('ai.annotation_translation_unavailable');
  else if (annotations.pending > 0) {
    progress.textContent = t('ai.annotation_translating', {
      done: number(annotations.translated), pending: number(annotations.pending),
    });
  } else progress.textContent = tn('ai.annotation_translated', annotations.translated);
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
  renderAnnotationLanguage(state.annotations);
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
  document.getElementById('my-ai-annotation-language').addEventListener('change', async (event) => {
    status.textContent = t('common.saving');
    try {
      renderMyAi(await setAnnotationLanguage(event.target.value));
      status.textContent = t('ai.annotation_language_saved');
    } catch (error) {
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
  // The server's own limits only matter when it may process.
  document.querySelectorAll('#ai-settings [data-ai-server-only]').forEach((row) => {
    row.hidden = !['server', 'auto'].includes(input.value);
  });
}

function bindModeCards() {
  const section = document.getElementById('ai-settings');
  if (!section || section.dataset.bound) return;
  section.dataset.bound = 'true';
  section.addEventListener('click', (event) => {
    const card = event.target.closest('[data-ai-mode]');
    if (!card) return;
    const input = section.querySelector('[data-setting="ai_processing"]');
    input.value = card.dataset.aiMode;
    syncAiModeCards();
    input.dispatchEvent(new Event('change', { bubbles: true }));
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

/* Who processes now and why, in the automatic mode (ADR 0003). */
function renderProcessingNow(state) {
  const line = document.getElementById('ai-processing-now');
  const now = state.processing;
  if (!line || state.mode !== 'auto' || !now) {
    if (line) line.hidden = true;
    return;
  }
  let text;
  if (now.accepting) text = t('ai.now_computers', { count: number(now.accepting) });
  else if (!state.server_can_process) text = t('ai.now_nobody');
  else text = t(now.server_working ? 'ai.now_server_working' : 'ai.now_server_ready');
  line.textContent = text;
  line.hidden = false;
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

const SIGLIP = 'google/siglip2-base-patch16-224';
const MODEL_LABELS = { [SIGLIP]: 'ai.model_siglip' };

/* The search model: which one the libraries use, the move to SigLIP 2 and how far it got.
   The move is the hidden ai_model_next setting; changing it saves like any other choice. */
function renderMigration(state) {
  const box = document.getElementById('ai-migration');
  const counted = state.accounts.filter((a) => a.ai_enabled);
  const failed = counted.reduce((sum, a) => sum + (a.failed || 0), 0);
  const retry = failed
    ? `<p class="system-hint">${tn('ai.failed_items', failed, { count: number(failed) })}</p>
      <div class="ai-model-actions">
        <button type="button" class="btn btn-subtle" data-retry-failed>${t('ai.retry_failed')}</button>
      </div>`
    : '';
  const current = counted.every((a) => a.model === SIGLIP) && counted.length ? SIGLIP : '';
  const currentLine = `<p>${escapeHtml(t('ai.model_current', { model: t(MODEL_LABELS[current] || 'ai.model_clip') }))}</p>`;
  const compare = `<a href="/ai-preview" target="_blank" rel="noopener">${t('ai.compare_models')} ↗</a>`;
  if (!state.model_next || current === state.model_next) {
    box.innerHTML = current === SIGLIP ? currentLine + retry : `${currentLine}
      <p class="system-hint">${t('ai.migrate_note')}</p>
      <div class="ai-model-actions">
        <button type="button" class="btn btn-subtle" data-migrate="${SIGLIP}">${t('ai.migrate_to_siglip')}</button>
        ${compare}
      </div>${retry}`;
    return;
  }
  const total = counted.reduce((sum, a) => sum + a.items, 0);
  // A library that already switched counts whole: its new vectors are its vectors now.
  const done = counted.reduce((sum, a) => sum + (a.model === state.model_next ? a.items : (a.migrated || 0)), 0);
  const switched = state.accounts.filter((a) => a.model === state.model_next).length;
  // Libraries the switch button can move: started, not switched. A library with
  // no new vectors at all is left moving by the server, so it adds nothing here.
  const left = counted
    .filter((a) => a.model !== state.model_next && a.migrated > 0)
    .reduce((sum, a) => sum + a.items - a.migrated, 0);
  const percent = total ? Math.min(100, Math.round((done / total) * 100)) : 0;
  box.innerHTML = `${currentLine}
    <p class="system-hint">${t('ai.migration', { done: number(done), total: number(total), percent })}${switched ? ` · ${tn('ai.migration_switched', switched)}` : ''}. ${t('ai.migration_note')}</p>
    <div class="ai-progress" role="progressbar" aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100">
      <span style="width:${percent}%"></span>
    </div>
    <div class="ai-model-actions">
      ${left ? `<button type="button" class="btn btn-subtle" data-finish-migration data-left="${left}">${t('ai.finish_migration')}</button>` : ''}
      <button type="button" class="btn btn-subtle" data-migrate="">${t('ai.migrate_cancel')}</button>
      ${compare}
    </div>${retry}`;
}

/* What of the search model sits in this server's memory, and a way to free it (core/model_host). */
function renderSearchModel(state) {
  const line = document.getElementById('search-model-state');
  const button = document.getElementById('search-model-unload');
  if (!line || !state) return;
  if (!state.available) {
    line.textContent = t('ai.search_model_unavailable');
    button.hidden = true;
    return;
  }
  const towerKeys = {
    image: 'ai.search_model_image',
    text: 'ai.search_model_text',
    audio: 'ai.search_model_audio',
    translator: 'ai.search_model_translator',
  };
  const parts = state.loaded.map((part) => {
    const size = part.bytes ? ` (≈${number(Math.round(part.bytes / 2 ** 20))} MB)` : '';
    return `${t(towerKeys[part.tower] || 'ai.search_model_text')}${size}`;
  });
  line.textContent = (parts.length ? t('ai.search_model_loaded', { parts: parts.join(', ') }) : t('ai.search_model_none'))
    + (state.memory_short ? ` ${t('ai.search_model_short')}` : '');
  button.hidden = !parts.length;
}

function bindSearchModel() {
  const button = document.getElementById('search-model-unload');
  if (!button || button.dataset.bound) return;
  button.dataset.bound = '1';
  button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      const result = await unloadSearchModel();
      renderSearchModel(result.search_model);
      toast(t('ai.search_model_unloaded'), 'success');
    } catch (error) {
      toast(t('common.error', { message: error.message }), 'error');
    } finally {
      button.disabled = false;
    }
  });
}

function bindMigration() {
  const box = document.getElementById('ai-migration');
  if (box.dataset.bound) return;
  box.dataset.bound = '1';
  box.addEventListener('click', async (event) => {
    if (event.target.closest('[data-finish-migration]')) {
      const left = Number(event.target.closest('[data-finish-migration]').dataset.left) || 0;
      const ok = await confirmModal(
        tn('ai.finish_migration_confirm', left, { count: number(left) }),
        { kicker: t('ai.model_title'), title: t('ai.finish_migration_title'), confirmLabel: t('ai.finish_migration') },
      );
      if (!ok) return;
      try {
        const { switched } = await finishMigration();
        toast(tn('ai.finish_migration_done', switched), 'success');
      } catch (error) {
        toast(t('common.error', { message: error.message }), 'error');
      }
      loadAdminAi();
      return;
    }
    if (event.target.closest('[data-retry-failed]')) {
      try {
        const { retried } = await retryFailedAi();
        toast(tn('ai.retry_failed_done', retried, { count: number(retried) }), 'success');
      } catch (error) {
        toast(t('common.error', { message: error.message }), 'error');
      }
      loadAdminAi();
      return;
    }
    const button = event.target.closest('[data-migrate]');
    if (!button) return;
    const input = document.querySelector('#ai-settings [data-setting="ai_model_next"]');
    input.value = button.dataset.migrate;
    input.dispatchEvent(new Event('change', { bubbles: true }));
  });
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
  bindMigration();
  try {
    const state = await getAdminAi();
    section.hidden = false;
    document.getElementById('ai-server-warning').hidden = state.server_can_process;
    renderWorkers(state.workers);
    bindWorkerActions();
    renderAccounts(state.accounts);
    renderMigration(state);
    renderSearchModel(state.search_model);
    bindSearchModel();
    renderProcessingNow(state);
    renderWorkerInstructions();
  } catch {
    section.hidden = true;
  }
  syncSettingsNav();
}
