// "Pastas dos computadores": keep folders of a computer in Iris, as the phone's
// backup does. Made for people who never opened a terminal: connecting a
// computer is "download, open, wait", and folders are picked from big
// shortcuts (Imagens, Vídeos...) or by browsing the computer from here.
// iris-sync does the work on the computer; it checks in every few seconds and
// picks up what is chosen here (see core/desktop_agents.py).
import { escapeHtml, fetchInfo } from './api.js?v=61';
import { confirmModal, openModal, toast } from './ui.js?v=14';
const { t, tn } = window.irisI18n;

const refreshTimers = new WeakMap();
let waitingForComputer = null; // ids known when an installer was downloaded

async function call(method, path, body) {
  const response = await fetch(path, {
    method,
    credentials: 'same-origin',
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401) { window.location.assign('/login'); throw new Error(t('common.session_expired')); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
  return data;
}

const base = (id) => `/api/sync/desktop/agents/${encodeURIComponent(id)}`;
const listAgents = async () => (await call('GET', '/api/sync/desktop/agents')).agents || [];

function folderName(path) {
  const parts = String(path).split(/[\\/]/).filter(Boolean);
  return parts.pop() || path;
}

function whenText(iso) {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const minutes = Math.round((Date.now() - date.getTime()) / 60000);
  if (minutes < 1) return t('desktop.just_now');
  if (minutes < 60) return t('desktop.minutes_ago', { minutes });
  return date.toLocaleString(window.irisI18n.locale(), { dateStyle: 'short', timeStyle: 'short' });
}

// ── A connected computer ───────────────────────────────────────────────────

function statusBlock(agent) {
  const s = agent.status || {};
  if (!agent.online) {
    return `<p class="desktop-status off">${t('desktop.sync_off')}${agent.checked_in_at ? ` · ${escapeHtml(t('devices.seen', { when: whenText(agent.checked_in_at) }))}` : ''}.</p>`;
  }
  if (s.state === 'syncing' && s.total) {
    const pct = Math.round((100 * s.done) / s.total);
    return `<p class="desktop-status">${t('desktop.sending', { done: s.done, total: s.total })}</p>
      <div class="desktop-progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"><span style="width:${pct}%"></span></div>`;
  }
  if (s.error) return `<p class="desktop-status warn">${t('desktop.sync_error')}</p>`;
  if (!agent.folders.length) return `<p class="desktop-status">${t('desktop.connected_choose')}</p>`;
  return `<p class="desktop-status ok">✓ ${t('desktop.up_to_date')}${s.last_pass_at ? ` · ${escapeHtml(t('desktop.checked', { when: whenText(s.last_pass_at) }))}` : ''}</p>`;
}

function foldersPart(agent) {
  const folders = agent.folders.map((folder) => `
    <li class="desktop-folder">
      <span class="desktop-folder-name" title="${escapeHtml(folder)}">📁 ${escapeHtml(folderName(folder))}
        <small>${escapeHtml(folder)}</small></span>
      <button class="btn btn-subtle" type="button" data-remove-folder="${escapeHtml(folder)}">${t('desktop.stop_sending')}</button>
    </li>`).join('');
  const failures = agent.status?.failures || [];
  const failed = failures.length ? `
      <details class="settings-more">
        <summary>${tn('desktop.not_sent', failures.length)}</summary>
        <ul class="desktop-failures">${failures.map((f) => `<li><strong>${escapeHtml(folderName(f.path))}</strong> — ${escapeHtml(f.error)}</li>`).join('')}</ul>
      </details>` : '';
  return `
    <section class="desktop-part" data-agent="${escapeHtml(agent.device_id)}">
      <h6>📁 ${t('desktop.folders_title')}${agent.status?.version ? ` <small class="desktop-version">Iris Sync ${escapeHtml(agent.status.version)}</small>` : ''}</h6>
      ${statusBlock(agent)}
      ${folders ? `<ul class="desktop-folders">${folders}</ul>` : ''}
      <div class="desktop-actions">
        <button class="btn btn-primary" type="button" data-add-folder ${agent.online ? '' : `disabled title="${t('desktop.turn_on_to_choose')}"`}>+ ${t('desktop.choose_folder')}</button>
        ${agent.folders.length ? `<button class="btn btn-subtle" type="button" data-sync-now ${agent.online ? '' : 'disabled'}>${t('desktop.check_now')}</button>` : ''}
      </div>
      ${failed}
    </section>`;
}

const AI_PAUSE_REASONS = {
  hours: 'desktop.pause_hours',
  computer: 'desktop.paused_by_you',
  instance: 'desktop.pause_instance',
  consent_off: 'desktop.pause_consent',
  not_accepted: 'desktop.pause_not_accepted',
};

function aiStatusText(ai) {
  const s = ai.status || {};
  if (!ai.online) return `${t('desktop.off')}${ai.checked_in_at ? ` · ${escapeHtml(t('devices.seen', { when: whenText(ai.checked_in_at) }))}` : ''}.`;
  if (ai.paused) return t('desktop.paused_by_you');
  if (s.state === 'working') return `${tn('desktop.processing', s.done || 0)} · ${t('desktop.queue', { count: s.queue || 0 })}`;
  if (s.state === 'paused') return escapeHtml(t(AI_PAUSE_REASONS[s.paused] || 'desktop.paused_on_server'));
  if (s.state === 'error') return t('desktop.ai_error');
  if (s.state === 'starting') return t('desktop.starting');
  return `✓ ${t('desktop.ai_up_to_date')}`;
}

// The server names the choices in Portuguese; known ones are shown in the interface language.
function hoursLabel(value, fallback) {
  const key = `desktop.hours_${value || 'always'}`;
  return window.IRIS_STRINGS.pt[key] !== undefined ? t(key) : fallback;
}

function aiPart(ai, hours) {
  const options = Object.entries(hours).map(([value, label]) =>
    `<option value="${escapeHtml(value)}" ${ai.hours === value ? 'selected' : ''}>${escapeHtml(hoursLabel(value, label))}</option>`).join('');
  return `
    <section class="desktop-part" data-ai="${escapeHtml(ai.device_id)}">
      <h6>🧠 ${t('desktop.ai_title')}${ai.status?.version ? ` <small class="desktop-version">worker ${escapeHtml(ai.status.version)}</small>` : ''}</h6>
      <p class="desktop-status">${aiStatusText(ai)}</p>
      <p class="system-hint">${t('desktop.ai_hint')}</p>
      <div class="desktop-actions">
        <button class="btn btn-subtle" type="button" data-ai-pause>${ai.paused ? `▶ ${t('ai.resume')}` : `⏸ ${t('ai.pause')}`}</button>
        <label class="desktop-ai-hours">${t('desktop.when_to_work')}
          <select data-ai-hours>${options}</select>
        </label>
      </div>
    </section>`;
}

function computerCard(computer, hours) {
  const sync = computer.sync
    ? foldersPart(computer.sync)
    : `<section class="desktop-part"><h6>📁 ${t('desktop.folders')}</h6>
        <p class="system-hint">${t('desktop.folders_need_installer')}</p></section>`;
  const ai = computer.ai
    ? aiPart(computer.ai, hours)
    : `<details class="settings-more desktop-ai-offer">
        <summary>🧠 ${t('desktop.has_gpu')}</summary>
        <p class="system-hint">${t('desktop.has_gpu_hint')}
          <a href="#" data-go-tab="system" data-go-target="my-ai-workers-box">${t('desktop.see_how')}</a></p>
      </details>`;
  return `
    <article class="desktop-agent">
      <div class="desktop-agent-head">
        <span class="desktop-agent-icon" aria-hidden="true">💻</span>
        <strong>${escapeHtml(computer.name)}</strong>
        <span class="desktop-online ${computer.online ? 'on' : ''}">${t(computer.online ? 'desktop.online' : 'desktop.offline')}</span>
      </div>
      ${sync}
      ${ai}
    </article>`;
}

// ── Connecting a computer: download, open, wait ────────────────────────────

function guessOs() {
  return /Windows/i.test(navigator.userAgent) ? 'windows' : 'linux';
}

function wizard(first) {
  const os = guessOs();
  return `
    <div class="desktop-wizard" data-os="${os}">
      ${first ? `<h5>${t('desktop.wizard_title')}</h5><p class="system-hint">${t('desktop.wizard_lead')}</p>` : ''}
      <ol class="desktop-steps">
        <li>
          <strong>${t('desktop.which_os')}</strong>
          <div class="desktop-os-choice">
            <button type="button" class="desktop-os ${os === 'windows' ? 'selected' : ''}" data-os="windows">🪟 Windows</button>
            <button type="button" class="desktop-os ${os === 'linux' ? 'selected' : ''}" data-os="linux">🐧 Linux</button>
          </div>
        </li>
        <li>
          <strong>${t('desktop.step_download_html')}</strong>
          <button type="button" class="btn btn-primary desktop-download" data-download>${t('desktop.download')}</button>
          <small class="system-hint">${t('desktop.download_hint')}</small>
        </li>
        <li>
          <strong>${t('desktop.open_file')}</strong>
          <div class="desktop-howto" data-howto="windows" ${os === 'windows' ? '' : 'hidden'}>
            <p>${t('desktop.windows_howto_html')}</p>
          </div>
          <div class="desktop-howto" data-howto="linux" ${os === 'linux' ? '' : 'hidden'}>
            <p>${t('desktop.linux_howto')}</p>
            <pre><code>sh ~/Downloads/instalar-iris.sh</code></pre>
            <button type="button" class="btn btn-subtle" data-copy="sh ~/Downloads/instalar-iris.sh">${t('desktop.copy')}</button>
          </div>
        </li>
      </ol>
      <p class="desktop-waiting" hidden><span class="desktop-spinner" aria-hidden="true"></span>
        ${t('desktop.waiting')}</p>
    </div>`;
}

async function downloadInstaller(os) {
  const response = await fetch('/api/sync/desktop/installer', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ os, server: window.location.origin }),
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.detail || `HTTP ${response.status}`);
  }
  const blob = await response.blob();
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = os === 'windows' ? 'Instalar Iris no computador.cmd' : 'instalar-iris.sh'; // i18n-ignore: the file names the instructions quote
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
}

// ── Choosing a folder ──────────────────────────────────────────────────────

// The folders people usually mean, in the languages a computer names them.
const COMMON = [
  { names: ['pictures', 'imagens', 'fotos', 'photos'], label: 'desktop.common_pictures', icon: '🖼️' },
  { names: ['videos', 'vídeos'], label: 'desktop.common_videos', icon: '🎬' }, // i18n-ignore: folder names as computers spell them
  { names: ['music', 'músicas', 'musicas', 'música'], label: 'desktop.common_music', icon: '🎵' }, // i18n-ignore: folder names as computers spell them
  { names: ['desktop', 'área de trabalho', 'area de trabalho'], label: 'desktop.common_desktop', icon: '🖥️' }, // i18n-ignore: folder names as computers spell them
  { names: ['downloads', 'transferências'], label: 'desktop.common_downloads', icon: '⬇️' }, // i18n-ignore: folder names as computers spell them
  { names: ['documents', 'documentos'], label: 'desktop.common_documents', icon: '📄' },
];

// Asks the computer for a folder's subfolders and waits for its answer.
async function listOnComputer(agentId, path, seconds = 40) {
  const { request_id: requestId } = await call('POST', `${base(agentId)}/browse`, { path });
  for (let attempt = 0; attempt < seconds + 5; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, attempt < 10 ? 300 : 1000));
    const result = await call('GET', `${base(agentId)}/browse/${encodeURIComponent(requestId)}`);
    if (result.state === 'done') return result;
    if (result.state === 'superseded') throw new Error(t('desktop.browse_superseded'));
  }
  throw new Error(t('desktop.no_answer'));
}

// Counts only what sits right in the folder, not in its subfolders: said plainly.
const mediaLabel = (count) => (count ? t('desktop.has_media') : '');

function pickFolder(agent) {
  return new Promise((resolve) => {
    const body = document.createElement('div');
    body.className = 'desktop-browser';
    let chosen = null;
    let finished = false;
    const finish = (value) => { if (!finished) { finished = true; resolve(value); } };
    const modal = openModal({
      kicker: agent.name,
      title: t('desktop.which_folder'),
      body,
      actions: [
        { label: t('common.cancel'), onClick: (close) => { close(); finish(null); } },
        { label: t('desktop.send_folder'), primary: true, onClick: (close) => { if (!chosen) return; close(); finish(chosen); } },
      ],
      onCancel: () => finish(null),
    });
    const confirm = modal.el.querySelector('.app-modal-actions .btn-primary');
    confirm.hidden = true;

    const loading = (text) => { body.innerHTML = `<p class="desktop-waiting"><span class="desktop-spinner" aria-hidden="true"></span>${text}</p>`; };

    // The computer's own folder window (Explorer, the GNOME/KDE picker), opened
    // there for the person sitting at it; Iris's browser stays as the fallback.
    async function nativeWindow() {
      loading(t('desktop.native_opened_html', { name: `<strong>${escapeHtml(agent.name)}</strong>` }));
      try {
        const result = await listOnComputer(agent.device_id, '::pick::', 300);
        if (result.path) { modal.close(); finish(result.path); return; }
        const unavailable = result.error === 'unavailable';
        await suggestions(t(unavailable ? 'desktop.native_unavailable' : 'desktop.none_chosen'), unavailable);
      } catch (err) {
        body.innerHTML = `<p class="system-warning">${escapeHtml(err.message)}</p>`;
      }
    }

    async function suggestions(note = '', nativeFailed = false) {
      loading(t('desktop.looking'));
      const home = agent.roots[0] || '';
      try {
        const listing = await listOnComputer(agent.device_id, home);
        const found = COMMON.map((kind) => ({
          ...kind,
          entry: listing.entries.find((e) => kind.names.includes(e.name.toLowerCase())),
        })).filter((kind) => kind.entry && !agent.folders.includes(kind.entry.path));
        chosen = null;
        confirm.hidden = true;
        const native = agent.status?.native_picker && !nativeFailed;
        body.innerHTML = `
          ${note ? `<p class="system-hint">${escapeHtml(note)}</p>` : ''}
          ${native ? `
            <button type="button" class="desktop-native-pick" data-native>
              <span aria-hidden="true">🗂️</span>
              <strong>${t('desktop.native_pick')}</strong>
              <small>${escapeHtml(t('desktop.native_pick_hint', { name: agent.name }))}</small>
            </button>
            ${found.length ? `<p class="system-hint">${t('desktop.or_tap')}</p>` : ''}` : (found.length ? `<p class="system-hint">${t('desktop.tap_folder')}</p>` : '')}
          <div class="desktop-suggestions">${found.map((kind) => `
            <button type="button" class="desktop-suggestion" data-pick="${escapeHtml(kind.entry.path)}">
              <span aria-hidden="true">${kind.icon}</span>
              <strong>${escapeHtml(t(kind.label))}</strong>
              <small>${escapeHtml(mediaLabel(kind.entry.media))}</small>
            </button>`).join('')}</div>
          <button type="button" class="btn btn-subtle" data-go="">📂 ${t(native ? 'desktop.browse_here' : 'desktop.browse_other')}</button>`;
      } catch (err) {
        body.innerHTML = `<p class="system-warning">${escapeHtml(err.message)}</p>`;
      }
    }

    async function show(path) {
      loading(t('desktop.opening'));
      try {
        const listing = await listOnComputer(agent.device_id, path);
        chosen = listing.path || null;
        confirm.hidden = !chosen;
        if (chosen) confirm.textContent = t('desktop.send_named', { name: folderName(chosen) });
        const up = listing.path
          ? `<button class="btn btn-subtle" type="button" data-go="${escapeHtml(listing.parent ?? '')}">← ${t('concepts.back')}</button>`
          : `<button class="btn btn-subtle" type="button" data-suggest>← ${t('desktop.common_folders')}</button>`;
        const rows = listing.entries.map((entry) => `
          <li><button class="desktop-browse-entry" type="button" data-go="${escapeHtml(entry.path)}">
            <span>📁 ${escapeHtml(entry.name)}</span><small>${entry.media ? escapeHtml(mediaLabel(entry.media)) : ''}</small>
          </button></li>`).join('');
        body.innerHTML = `
          <div class="desktop-browse-path">${up}<strong>${escapeHtml(listing.path ? folderName(listing.path) : t('desktop.this_computer'))}</strong></div>
          ${listing.error ? `<p class="system-warning">${escapeHtml(listing.error)}</p>` : ''}
          <ul class="desktop-browse-list">${rows || `<li class="system-hint">${t('desktop.no_folders_inside')}</li>`}</ul>
          <p class="system-hint">${listing.path
            ? t('desktop.open_or_send_html', { name: `<strong>${escapeHtml(folderName(listing.path))}</strong>` })
            : t('desktop.open_a_place')}</p>`;
      } catch (err) {
        body.innerHTML = `<p class="system-warning">${escapeHtml(err.message)}</p>`;
      }
    }

    body.addEventListener('click', (event) => {
      const pick = event.target.closest('[data-pick]');
      if (pick) { modal.close(); finish(pick.dataset.pick); return; }
      const go = event.target.closest('[data-go]');
      if (go) { show(go.dataset.go); return; }
      if (event.target.closest('[data-native]')) { nativeWindow(); return; }
      if (event.target.closest('[data-suggest]')) suggestions();
    });
    suggestions();
  });
}

async function addFolder(agent, box) {
  const folder = await pickFolder(agent);
  if (!folder) return;
  if (agent.folders.includes(folder)) { toast(t('desktop.already_sending'), 'info'); return; }
  await call('PUT', `${base(agent.device_id)}/folders`, { folders: [...agent.folders, folder] });
  toast(t('desktop.folder_added', { name: folderName(folder) }), 'success');
  await loadDesktopFolders(box);
}

// ── The section ────────────────────────────────────────────────────────────

// Draws the computers (or the "connect a computer" steps) into ``box``: the
// settings section, or the window opened from Importar, Organizar or Início.
export async function loadDesktopFolders(box = document.getElementById('desktop-agents')) {
  if (!box || !box.isConnected) return;
  let computers = [];
  let hours = {};
  try {
    ({ computers = [], ai_hours: hours = {} } = await call('GET', '/api/sync/desktop/computers'));
  } catch (err) {
    box.textContent = t('common.error', { message: err.message });
    return;
  }
  const agents = computers.map((c) => c.sync).filter(Boolean);
  // A computer that just connected after an installer download: straight to its folders.
  if (waitingForComputer) {
    const fresh = agents.find((a) => !waitingForComputer.has(a.device_id) && a.online);
    if (fresh) {
      waitingForComputer = null;
      toast(t('desktop.computer_connected', { name: fresh.name }), 'success');
      setTimeout(() => addFolder(fresh, box).catch((err) => toast(t('common.error', { message: err.message }), 'error')), 300);
    }
  }
  const openWizard = box.querySelector('.desktop-wizard:not([hidden])') && waitingForComputer;
  if (!openWizard) {
    box.innerHTML = computers.length
      ? computers.map((c) => computerCard(c, hours)).join('') + `<details class="settings-more"><summary>${t('desktop.connect_another')}</summary>${wizard(false)}</details>`
      : wizard(true);
  }
  clearTimeout(refreshTimers.get(box));
  const panelShown = !box.closest('[hidden]');
  if (panelShown && (computers.length || waitingForComputer)) {
    refreshTimers.set(box, setTimeout(() => loadDesktopFolders(box), waitingForComputer ? 3000 : 5000));
  }
}

export function bindDesktopFolders(box = document.getElementById('desktop-agents')) {
  if (!box || box.dataset.bound) return;
  box.dataset.bound = 'true';
  box.addEventListener('change', async (event) => {
    const select = event.target.closest('[data-ai-hours]');
    const part = event.target.closest('[data-ai]');
    if (!select || !part) return;
    try {
      await call('PUT', `/api/sync/desktop/ai/${encodeURIComponent(part.dataset.ai)}`, { hours: select.value });
      toast(t(select.value ? 'desktop.hours_night_saved' : 'desktop.hours_always_saved'), 'success');
    } catch (err) {
      toast(t('common.error', { message: err.message }), 'error');
    }
  });
  box.addEventListener('click', async (event) => {
    const wizardBox = event.target.closest('.desktop-wizard');
    if (wizardBox) {
      const osButton = event.target.closest('[data-os]:not(.desktop-wizard)');
      if (osButton) {
        wizardBox.dataset.os = osButton.dataset.os;
        wizardBox.querySelectorAll('.desktop-os').forEach((b) => b.classList.toggle('selected', b === osButton));
        wizardBox.querySelectorAll('[data-howto]').forEach((h) => { h.hidden = h.dataset.howto !== osButton.dataset.os; });
        return;
      }
      const copy = event.target.closest('[data-copy]');
      if (copy) {
        navigator.clipboard?.writeText(copy.dataset.copy).then(() => toast(t('common.copied'), 'success'), () => {});
        return;
      }
      if (event.target.closest('[data-download]')) {
        try {
          const known = new Set((await listAgents()).map((a) => a.device_id));
          await downloadInstaller(wizardBox.dataset.os);
          waitingForComputer = known;
          wizardBox.querySelector('.desktop-waiting').hidden = false;
          loadDesktopFolders(box);
        } catch (err) {
          toast(t('common.error', { message: err.message }), 'error');
        }
      }
      return;
    }
    const aiPartEl = event.target.closest('[data-ai]');
    if (aiPartEl && event.target.closest('[data-ai-pause]')) {
      try {
        const { computers = [] } = await call('GET', '/api/sync/desktop/computers');
        const ai = computers.map((c) => c.ai).find((a) => a && a.device_id === aiPartEl.dataset.ai);
        if (!ai) return;
        await call('PUT', `/api/sync/desktop/ai/${encodeURIComponent(ai.device_id)}`, { paused: !ai.paused });
        toast(t(ai.paused ? 'desktop.ai_resumed' : 'desktop.ai_paused'), 'success');
        await loadDesktopFolders(box);
      } catch (err) {
        toast(t('common.error', { message: err.message }), 'error');
      }
      return;
    }
    const card = event.target.closest('[data-agent]');
    if (!card) return;
    try {
      const agent = (await listAgents()).find((a) => a.device_id === card.dataset.agent);
      if (!agent) return;
      if (event.target.closest('[data-add-folder]')) {
        await addFolder(agent, box);
      } else if (event.target.closest('[data-remove-folder]')) {
        const folder = event.target.closest('[data-remove-folder]').dataset.removeFolder;
        const ok = await confirmModal(
          t('desktop.stop_confirm', { name: folderName(folder) }),
          { kicker: agent.name, title: t('desktop.stop_title'), confirmLabel: t('desktop.stop') });
        if (!ok) return;
        await call('PUT', `${base(agent.device_id)}/folders`, { folders: agent.folders.filter((f) => f !== folder) });
        await loadDesktopFolders(box);
      } else if (event.target.closest('[data-sync-now]')) {
        await call('POST', `${base(agent.device_id)}/sync-now`);
        toast(t('desktop.checking_now'), 'success');
      }
    } catch (err) {
      toast(t('common.error', { message: err.message }), 'error');
    }
  });
}

// Opened from wherever someone wants their computer's photos in Iris (Início,
// Organizar, Importar, an empty gallery): the same steps, in a window, so no
// one has to find them in the settings.
export function openDesktopFoldersWindow() {
  const box = document.createElement('div');
  box.className = 'desktop-agents';
  openModal({
    kicker: t('desktop.kicker'),
    title: t('desktop.window_title'),
    body: box,
    actions: [{ label: t('common.close'), onClick: (close) => { close(); loadDesktopFolders(); } }],
    onCancel: () => loadDesktopFolders(),
  });
  box.insertAdjacentHTML('beforebegin', `<p class="system-hint">${t('desktop.window_lead')}</p>`);
  bindDesktopFolders(box);
  loadDesktopFolders(box);
}

// "+ Adicionar fotos": the ways in, in plain words, instead of dropping
// someone on the settings page. Sending files now still goes to Importar.
export async function openAddMediaWindow() {
  let accounts = true;
  try { accounts = Boolean((await fetchInfo()).multiuser); } catch { /* offer everything */ }
  const body = document.createElement('div');
  body.className = 'add-media-choices';
  body.innerHTML = `
    ${accounts ? `<button type="button" class="add-media-choice" data-desktop-open>
      <span aria-hidden="true">💻</span>
      <strong>${t('add.computer')}</strong>
      <small>${t('add.computer_hint')}</small>
    </button>` : ''}
    <button type="button" class="add-media-choice" data-go-tab="system" data-go-target="import-section">
      <span aria-hidden="true">📤</span>
      <strong>${t('add.now')}</strong>
      <small>${t('add.now_hint')}</small>
    </button>
    ${accounts ? `<button type="button" class="add-media-choice" data-go-tab="system" data-go-target="devices-panel">
      <span aria-hidden="true">📱</span>
      <strong>${t('add.phone')}</strong>
      <small>${t('add.phone_hint')}</small>
    </button>` : ''}`;
  const modal = openModal({ kicker: t('common.add'), title: t('add.title'), body });
  // Each choice does its own thing (the handlers below and in app.js); this window just goes.
  body.addEventListener('click', (event) => { if (event.target.closest('button')) modal.close(); });
}

document.addEventListener('click', (event) => {
  if (event.target.closest('[data-desktop-open]')) {
    event.preventDefault();
    openDesktopFoldersWindow();
  } else if (event.target.closest('[data-add-media]')) {
    event.preventDefault();
    openAddMediaWindow();
  }
});

// The shortcut iris-sync leaves on the computer opens Iris at #computadores.
// Read now, while this module loads: the app's router replaces an address it
// does not know (with #home) before the page finishes starting.
const openedAtComputers = window.location.hash === '#computadores';
window.addEventListener('hashchange', () => {
  if (window.location.hash === '#computadores') openDesktopFoldersWindow();
});
if (openedAtComputers) setTimeout(openDesktopFoldersWindow, 300);
