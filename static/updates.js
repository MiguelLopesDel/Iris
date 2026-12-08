// Release updates for administrators: the running version, the newest
// published release, and "update now", which hands the job to the host agent
// (scripts/server.sh updater install). The server restarts during an update,
// so progress is polled until it answers again.

import { applyUpdate, checkForUpdate, getUpdateStatus } from './api.js?v=63';
import { toast } from './ui.js?v=14';
const { t, tn } = window.irisI18n;

let poll = null;
let bound = false;

const STATE_TEXT = {
  running: 'updates.running',
  done: 'updates.done',
  failed: 'updates.failed',
};

function formatWhen(iso) {
  if (!iso) return '—';
  return new Date(iso).toLocaleString(window.irisI18n.locale(), { dateStyle: 'short', timeStyle: 'short' });
}

function render(state) {
  const section = document.getElementById('update-settings');
  const updater = state.updater || {};
  const status = updater.status || {};
  const busy = updater.pending || status.state === 'running';

  document.getElementById('update-current').textContent = state.current || '?';
  document.getElementById('update-latest').textContent = state.latest
    ? state.latest
    : t(state.enabled ? 'updates.not_checked' : 'updates.check_off');
  document.getElementById('update-checked').textContent = state.checked_at
    ? t('updates.checked_at', { when: formatWhen(state.checked_at) }) + (state.error ? ` · ${state.error}` : '')
    : (state.error || '');

  const available = document.getElementById('update-available');
  available.hidden = !state.available;
  available.textContent = state.available ? t('updates.available', { version: state.latest }) : '';

  const button = document.getElementById('update-apply');
  button.hidden = !state.available || !updater.installed;
  button.disabled = busy;
  document.getElementById('update-agent-missing').hidden = !state.available || updater.installed;

  const progress = document.getElementById('update-progress');
  const textKey = busy ? STATE_TEXT.running : STATE_TEXT[status.state];
  const text = textKey ? t(textKey) : '';
  progress.hidden = !text;
  progress.classList.toggle('danger-text', status.state === 'failed' && !busy);
  progress.textContent = !text ? '' : status.state === 'done' && !busy
    ? t('updates.done_detail', { text, from: status.from || '?', to: status.to || '?', when: formatWhen(status.finished_at) })
    : text;

  document.querySelector('.settings-nav [data-page="server"]')?.classList.toggle('has-update', !!state.available);
  section.dataset.busy = busy ? '1' : '';
  return busy;
}

// ── An update under way, followed from any tab ────────────────────────────
// The host agent replaces the server, which goes quiet for a few minutes and
// comes back with the new version. A bar on top says so wherever the
// administrator is, and once the new server answers the page reloads, so it
// runs the new interface instead of the one it was opened with.

const UPDATED_KEY = 'iris-updated-to';
let loadedVersion = null;
let startedAt = null;

function progressBar() {
  let bar = document.getElementById('update-progress-bar');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'update-progress-bar';
    bar.setAttribute('role', 'status');
    document.body.prepend(bar);
  }
  return bar;
}

function minutesSince(start) {
  return Math.max(0, Math.floor((Date.now() - start) / 60000));
}

function showUnderWay(state, unreachable) {
  if (startedAt === null) {
    const started = Date.parse(state?.updater?.status?.started_at || '');
    startedAt = Number.isNaN(started) ? Date.now() : started;
  }
  const bar = progressBar();
  bar.classList.remove('failed');
  const minutes = minutesSince(startedAt);
  bar.textContent = (unreachable ? t('updates.bar_restarting') : t('updates.bar_running'))
    + (minutes ? ` · ${tn('updates.bar_minutes', minutes)}` : '');
}

function showFailed() {
  const bar = progressBar();
  bar.classList.add('failed');
  bar.textContent = t('updates.failed');
  startedAt = null;
}

function finished(state) {
  const bar = document.getElementById('update-progress-bar');
  if (state.current && loadedVersion && state.current !== loadedVersion) {
    try { sessionStorage.setItem(UPDATED_KEY, state.current); } catch { /* the reload still happens */ }
    window.location.reload();
    return;
  }
  if (bar && state.updater?.status?.state === 'failed') showFailed();
  else if (bar) { bar.remove(); startedAt = null; }
}

let pollErrors = 0;
const MAX_UPDATE_POLL_ERRORS = 60;

async function refresh(load = getUpdateStatus) {
  clearTimeout(poll);
  if (document.hidden) return;
  let state;
  try {
    state = await load();
    pollErrors = 0;
  } catch (error) {
    // While the update restarts the server, requests fail: keep waiting with bounded backoff.
    if (startedAt !== null) {
      pollErrors += 1;
      showUnderWay(null, true);
      if (pollErrors < MAX_UPDATE_POLL_ERRORS) {
        const delay = Math.min(15000, 5000 + (pollErrors - 1) * 1000);
        poll = setTimeout(refresh, delay);
      }
    } else {
      const checked = document.getElementById('update-checked');
      if (checked) checked.textContent = t('common.error', { message: error.message });
    }
    return;
  }
  if (loadedVersion === null) loadedVersion = state.current || null;
  const busy = document.getElementById('update-settings') ? render(state) : isBusy(state);
  if (busy) {
    showUnderWay(state, false);
    poll = setTimeout(refresh, 5000);
  } else {
    finished(state);
  }
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && startedAt !== null) {
    pollErrors = 0;
    refresh();
  } else if (document.hidden) {
    clearTimeout(poll);
  }
});

function isBusy(state) {
  const updater = state.updater || {};
  return Boolean(updater.pending || updater.status?.state === 'running');
}

export function loadUpdates() {
  if (!bound) {
    bound = true;
    document.getElementById('update-check').addEventListener('click', () => refresh(checkForUpdate));
    const apply = document.getElementById('update-apply');
    apply.addEventListener('click', async () => {
      const latest = document.getElementById('update-latest').textContent;
      if (!window.confirm(t('updates.confirm', { version: latest }))) return;
      apply.disabled = true;  // one request, even on a double click
      try {
        await applyUpdate();
        startedAt = Date.now();
      } catch (error) {
        // Already under way (another tab, another administrator): follow that one.
        toast(error.message, 'info');
      }
      refresh();
    });
  }
  refresh();
}

// ── A newer release, told to the administrator wherever they are ──────────
// The server checks GitHub on its own every few hours; without this, only
// someone who opened Settings › Updates would ever find out.

const DISMISSED_KEY = 'iris-update-dismissed';

function dismissedVersion() {
  try { return localStorage.getItem(DISMISSED_KEY); } catch { return null; }
}

function rememberDismissed(version) {
  try { localStorage.setItem(DISMISSED_KEY, version); } catch { /* private mode: asks again next time */ }
}

function showNotice(version) {
  const container = document.getElementById('toast-container');
  if (!container || container.querySelector('.update-notice')) return;
  const notice = document.createElement('div');
  notice.classList.add('toast', 'info', 'update-notice');
  notice.setAttribute('role', 'status');
  const text = document.createElement('span');
  text.textContent = t('updates.notice', { version });
  const see = document.createElement('button');
  see.type = 'button';
  see.className = 'btn-link';
  see.dataset.goTab = 'system';
  see.dataset.goTarget = 'update-settings';
  see.textContent = t('updates.notice_see');
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'update-notice-close';
  close.setAttribute('aria-label', t('updates.notice_dismiss'));
  close.textContent = '✕';
  // Either answer means "seen": the notice comes back only for a newer version.
  [see, close].forEach((button) => button.addEventListener('click', () => {
    rememberDismissed(version);
    notice.remove();
  }));
  notice.append(text, see, close);
  container.appendChild(notice);
}

/** For an administrator: mark the settings button and say once per version. */
export async function announceUpdate(user) {
  if (!user || !user.is_admin) return;
  let justUpdated = null;
  try {
    justUpdated = sessionStorage.getItem(UPDATED_KEY);
    sessionStorage.removeItem(UPDATED_KEY);
  } catch { /* nothing to say then */ }
  if (justUpdated) toast(t('updates.updated_to', { version: justUpdated }), 'success');
  let state;
  try { state = await getUpdateStatus(); } catch { return; }
  if (loadedVersion === null) loadedVersion = state.current || null;
  if (isBusy(state)) { refresh(); return; }
  if (!state.available || !state.latest) return;
  document.querySelector('.settings-shortcut')?.classList.add('has-update');
  document.querySelector('.settings-nav [data-page="server"]')?.classList.add('has-update');
  if (dismissedVersion() !== state.latest) showNotice(state.latest);
}
