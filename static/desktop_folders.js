// "Pastas dos computadores": keep folders of a computer in Iris, as the phone's
// backup does. Made for people who never opened a terminal: connecting a
// computer is "download, open, wait", and folders are picked from big
// shortcuts (Imagens, Vídeos...) or by browsing the computer from here.
// iris-sync does the work on the computer; it checks in every few seconds and
// picks up what is chosen here (see core/sync/desktop_agents.py).
import { escapeHtml, fetchInfo } from './api.js?v=71';
import { confirmModal, openModal, toast } from './ui.js?v=18';
const { t, tn } = window.irisI18n;

const refreshTimers = new WeakMap();
let waitingForComputer = null; // ids known when an installer was downloaded

async function call(method, path, body, { signal } = {}) {
  const response = await fetch(path, {
    method,
    credentials: 'same-origin',
    signal,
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
//
// One panel per computer: a card that says what is happening now, its folders
// as albums (the last pictures sent, a badge, an on/off switch), the photo
// folders it could also send, and its AI worker. A folder opens into its
// numbers and the files that did not go, each with the reason in plain words.

const ICONS = {
  pc: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M2 20h20"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  alert: '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><path d="M12 9v4M12 17h.01"/>',
  moon: '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
  upload: '<path d="M12 16V4M6 10l6-6 6 6"/><path d="M4 20h16"/>',
  folder: '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',
  image: '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/>',
  video: '<rect x="2" y="5" width="15" height="14" rx="2"/><path d="m17 10 5-3v10l-5-3"/>',
  audio: '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
  download: '<path d="M12 4v12M6 10l6 6 6-6"/><path d="M4 20h16"/>',
  screen: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>',
  cloud: '<path d="M18 10h-1.26A8 8 0 1 0 9 20h9a5 5 0 0 0 0-10z"/>',
  chip: '<rect x="5" y="5" width="14" height="14" rx="2"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/>',
  back: '<path d="m15 18-6-6 6-6"/>',
  next: '<path d="m9 18 6-6-6-6"/>',
  close: '<path d="M18 6 6 18M6 6l12 12"/>',
};
const icon = (name, small = false) =>
  `<svg class="dsk-ico${small ? ' dsk-ico-sm' : ''}" viewBox="0 0 24 24" aria-hidden="true">${ICONS[name]}</svg>`;

const count = (n) => Number(n || 0).toLocaleString(window.irisI18n.locale());
const pathOf = (agent, folder) => (agent.status?.folders || []).find((f) => f.path === folder);
const failuresOf = (agent, folder) => (agent.status?.failures || []).filter((f) => !folder || f.folder === folder);

// Why a file did not go, as iris-sync names it (desktop/iris_sync.py FAILURE_CODES).
const FAILURE_TEXT = {
  no_space: ['desktop.fail_no_space', 'desktop.fail_no_space_hint'],
  damaged: ['desktop.fail_damaged', 'desktop.fail_damaged_hint'],
  permission: ['desktop.fail_permission', 'desktop.fail_permission_hint'],
  unreadable: ['desktop.fail_unreadable', 'desktop.fail_unreadable_hint'],
  network: ['desktop.fail_network', 'desktop.fail_network_hint'],
  rejected: ['desktop.fail_rejected', ''],
  server: ['desktop.fail_server', ''],
};

const SUGGESTION_TEXT = {
  pictures: ['desktop.common_pictures', 'image'],
  screenshots: ['desktop.common_screenshots', 'screen'],
  videos: ['desktop.common_videos', 'video'],
  downloads: ['desktop.common_downloads', 'download'],
  desktop: ['desktop.common_desktop', 'screen'],
  onedrive: ['desktop.common_onedrive', 'cloud'],
};

const VIDEO = /\.(mp4|mov|m4v|mkv|webm|avi|3gp)$/i;
const AUDIO = /\.(mp3|m4a|aac|wav|flac|ogg|oga|opus|wma)$/i;
const fileIcon = (path) => icon(VIDEO.test(path) ? 'video' : AUDIO.test(path) ? 'audio' : 'image');

function etaText(seconds) {
  if (seconds === null || seconds === undefined) return t('desktop.eta_unknown');
  if (seconds < 60) return t('desktop.eta_moment');
  if (seconds < 5400) return tn('desktop.eta_minutes', Math.round(seconds / 60));
  return tn('desktop.eta_hours', Math.round(seconds / 3600));
}

// A mosaic of the last pictures sent from a folder; ``inside`` goes over it (the badge).
function coverHtml(urls, className, inside = '') {
  const shown = (urls || []).slice(0, 3);
  if (!shown.length) return `<span class="${className} empty">${icon('folder')}${inside}</span>`;
  return `<span class="${className} n${shown.length}">${shown.map((url) =>
    `<img src="${escapeHtml(url)}" alt="" loading="lazy">`).join('')}${inside}</span>`;
}

// What a folder's badge, subtitle and look say: kept, being sent, waiting, gone.
function folderState(agent, folder) {
  const stats = pathOf(agent, folder);
  const s = agent.status || {};
  if (!stats) return { badge: '', sub: t('desktop.folder_waiting_first'), waiting: true };
  if (stats.missing) return { badge: escapeHtml(t('desktop.folder_missing')), sub: t('desktop.folder_missing_hint'), waiting: true };
  const sending = s.state === 'syncing' && s.current_folder === folder;
  const pct = stats.files ? Math.round((100 * stats.in_iris) / stats.files) : 100;
  if (sending) {
    return {
      badge: `<span class="dsk-ring" style="--p:${pct}"></span>${count(stats.in_iris)} / ${count(stats.files)}`,
      sub: t('desktop.folder_sending'),
    };
  }
  if (stats.pending) {
    return {
      badge: `<span class="dsk-ring" style="--p:${pct}"></span>${escapeHtml(t('desktop.folder_queued'))}`,
      sub: tn('desktop.items_queued', stats.pending, { count: count(stats.pending) }),
      waiting: true,
    };
  }
  return {
    badge: `<span class="dsk-ok-dot">${icon('check', true)}</span>${escapeHtml(t('desktop.folder_kept'))}`,
    sub: tn('desktop.items', stats.in_iris, { count: count(stats.in_iris) }),
  };
}

// A folder as the desktop apps list it (Drive, OneDrive, Fotos): a cover, the
// name, the full path below it so two "Imagens" are told apart, its state.
function folderRow(agent, folder) {
  const state = folderState(agent, folder);
  const failed = pathOf(agent, folder)?.failed || failuresOf(agent, folder).length;
  const name = folderName(folder);
  const open = `data-show-folder="${escapeHtml(folder)}"`;
  return `
    <li class="dsk-row${state.waiting ? ' waiting' : ''}">
      <button class="dsk-row-main" type="button" ${open} aria-label="${escapeHtml(t('desktop.open_folder', { name }))}">
        ${coverHtml(agent.covers?.[folder], 'dsk-thumb')}
        <span class="dsk-row-text">
          <strong>${escapeHtml(name)}</strong>
          <span class="dsk-row-path">${escapeHtml(folder)}</span>
          <small class="dsk-row-state">${state.badge ? `<span class="dsk-state">${state.badge}</span><span aria-hidden="true">·</span>` : ''}<span>${escapeHtml(state.sub)}</span></small>
        </span>
      </button>
      ${failed ? `<button class="dsk-problem" type="button" ${open} aria-label="${escapeHtml(tn('desktop.not_sent', failed))}">!&nbsp;${count(failed)}</button>` : ''}
      <button class="dsk-switch" type="button" role="switch" aria-checked="true" data-stop-folder="${escapeHtml(folder)}"
        aria-label="${escapeHtml(t('desktop.send_folder_named', { name }))}"></button>
    </li>`;
}

// Paused on the computer itself (`iris-sync pause`): only there can it be resumed.
const pausedHere = (status) => status?.state === 'paused' && !!status.paused_here;

function pausedHereText(status) {
  if (!status.paused_until) return t('desktop.paused_here');
  const when = new Date(status.paused_until * 1000)
    .toLocaleString(window.irisI18n.locale(), { dateStyle: 'short', timeStyle: 'short' });
  return t('desktop.paused_here_until', { when });
}

const canSyncNow = (agent) => agent.online && !pausedHere(agent.status);

function heroCard(agent) {
  const s = agent.status || {};
  const stats = s.folders || [];
  const pending = stats.reduce((sum, f) => sum + (f.pending || 0), 0);
  const kept = stats.reduce((sum, f) => sum + (f.in_iris || 0), 0);
  const failures = failuresOf(agent);
  let hero;
  if (!agent.online) {
    hero = pending
      ? { tone: 'off', icon: 'moon', title: tn('desktop.left_to_send', pending, { count: count(pending) }), text: t('desktop.continues_when_on') }
      : { tone: 'off', icon: 'moon', title: t('desktop.status_off'), text: t('desktop.resumes_when_on') };
  } else if (pausedHere(s)) {
    hero = { tone: 'off', icon: 'moon', title: t('desktop.paused_here_title'), text: pausedHereText(s) };
  } else if (s.state === 'syncing' && s.total && s.done < s.total) {
    const folder = s.current_folder || '';
    const pct = Math.round((100 * s.done) / s.total);
    const thumb = agent.covers?.[folder]?.[0];
    return `
      <div class="dsk-hero">
        <div class="dsk-hero-top">
          ${thumb ? `<img class="dsk-hero-thumb" src="${escapeHtml(thumb)}" alt="">` : `<span class="dsk-hero-icon">${icon('upload')}</span>`}
          <div class="dsk-hero-text">
            <strong>${escapeHtml(tn('desktop.sending_items', s.total - s.done, { count: count(s.total - s.done) }))}${folder ? ` · ${escapeHtml(folderName(folder))}` : ''}</strong>
            <span>${escapeHtml(etaText(s.eta_seconds))} · ${escapeHtml(t('desktop.can_close'))}</span>
          </div>
          <span class="dsk-hero-pct">${pct}%</span>
        </div>
        <div class="dsk-track" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"><span style="width:${pct}%"></span></div>
        ${failureAlert(failures)}
      </div>`;
  } else if (s.error) {
    hero = { tone: 'warn', icon: 'alert', title: t('desktop.sync_error_title'), text: t('desktop.sync_error') };
  } else if (pending) {
    hero = { tone: '', icon: 'upload', title: tn('desktop.left_to_send', pending, { count: count(pending) }), text: t('desktop.waiting_hint') };
  } else {
    hero = { tone: 'ok', icon: 'check', title: t('desktop.all_kept'), text: `${tn('desktop.items_up_to_date', kept, { count: count(kept) })} · ${t('desktop.news_go_alone')}` };
  }
  return `
    <div class="dsk-hero ${hero.tone}">
      <div class="dsk-hero-top">
        <span class="dsk-hero-icon">${icon(hero.icon)}</span>
        <div class="dsk-hero-text"><strong>${escapeHtml(hero.title)}</strong><span>${escapeHtml(hero.text)}</span></div>
      </div>
      ${failureAlert(failures)}
    </div>`;
}

function failureAlert(failures) {
  if (!failures.length) return '';
  const folders = [...new Set(failures.map((f) => f.folder))];
  const what = folders.length === 1
    ? t('desktop.not_sent_in_html', { count: `<strong>${escapeHtml(tn('desktop.files', failures.length, { count: count(failures.length) }))}</strong>`, name: escapeHtml(folderName(folders[0])) })
    : `<strong>${escapeHtml(tn('desktop.not_sent', failures.length))}</strong>`;
  return `
    <div class="dsk-alert">
      <span>${icon('alert', true)}<span>${what}</span></span>
      <button class="dsk-link-btn" type="button" data-show-folder="${escapeHtml(folders[0])}">${t('desktop.see_details')}</button>
    </div>`;
}

function suggestionsBlock(agent) {
  const found = (agent.status?.suggestions || []).filter((f) => !agent.folders.includes(f.path));
  if (!found.length) return '';
  return `
    <div class="dsk-suggest">
      <div class="dsk-section-head"><h4>${t('desktop.also_found')}</h4></div>
      <div class="dsk-suggest-list">${found.map((f) => {
        const [label, kind] = SUGGESTION_TEXT[f.kind] || ['', 'folder'];
        const name = label ? t(label) : folderName(f.path);
        const amount = f.more ? t('desktop.items_more', { count: count(f.media) }) : tn('desktop.items', f.media, { count: count(f.media) });
        return `
          <div class="dsk-suggest-row">
            <span class="dsk-chip">${icon(kind)}</span>
            <div class="dsk-suggest-text"><strong>${escapeHtml(name)}</strong>
              <span class="dsk-row-path">${escapeHtml(f.path)}</span>
              <small>${escapeHtml(amount)} · ${escapeHtml(t('desktop.not_sending'))}</small></div>
            <button class="dsk-switch" type="button" role="switch" aria-checked="false" data-start-folder="${escapeHtml(f.path)}"
              aria-label="${escapeHtml(t('desktop.send_folder_named', { name }))}" ${agent.online ? '' : 'disabled'}></button>
          </div>`;
      }).join('')}</div>
    </div>`;
}

const AI_PAUSE_REASONS = {
  hours: 'desktop.pause_hours',
  computer: 'desktop.paused_by_you',
  instance: 'desktop.pause_instance',
  consent_off: 'desktop.pause_consent',
  not_accepted: 'desktop.pause_not_accepted',
};

function aiSummary(ai) {
  const s = ai.status || {};
  if (!ai.online) return t('desktop.resumes_when_on');
  if (pausedHere(s)) return pausedHereText(s);
  if (ai.paused) return t('desktop.paused_by_you');
  if (s.state === 'working') return `${tn('desktop.processing', s.done || 0)} · ${t('desktop.queue', { count: s.queue || 0 })}`;
  if (s.state === 'paused') return t(AI_PAUSE_REASONS[s.paused] || 'desktop.paused_on_server');
  if (s.state === 'error') return t('desktop.ai_error');
  if (s.state === 'starting') return t('desktop.starting');
  return t('desktop.ai_up_to_date');
}

// The server names the choices in Portuguese; known ones are shown in the interface language.
function hoursLabel(value, fallback) {
  const key = `desktop.hours_${value || 'always'}`;
  return window.IRIS_STRINGS.pt[key] !== undefined ? t(key) : fallback;
}

function aiFoot(ai, hours) {
  if (!ai) {
    return `
      <div class="dsk-foot muted">
        <span class="dsk-foot-icon">${icon('chip', true)}</span>
        <div class="dsk-foot-text"><strong>${t('desktop.ai_title')}</strong><span>${t('desktop.ai_missing')}</span></div>
        <a class="btn-link" href="#" data-go-tab="system" data-go-target="my-ai-workers-box">${t('desktop.see_how')}</a>
      </div>`;
  }
  const options = Object.entries(hours).map(([value, label]) =>
    `<option value="${escapeHtml(value)}" ${ai.hours === value ? 'selected' : ''}>${escapeHtml(hoursLabel(value, label))}</option>`).join('');
  return `
    <div class="dsk-foot" data-ai="${escapeHtml(ai.device_id)}">
      <span class="dsk-foot-icon">${icon('chip', true)}</span>
      <div class="dsk-foot-text" title="${escapeHtml(t('desktop.ai_hint'))}"><strong>${t('desktop.ai_here')}</strong><span>${escapeHtml(aiSummary(ai))}</span></div>
      <select data-ai-hours aria-label="${escapeHtml(t('desktop.when_to_work'))}">${options}</select>
      <button class="btn btn-subtle" type="button" data-ai-pause>${ai.paused ? t('ai.resume') : t('ai.pause')}</button>
    </div>`;
}

function lastSeen(computer) {
  const seen = [computer.sync?.checked_in_at, computer.ai?.checked_in_at].filter(Boolean).sort().pop();
  return seen ? t('devices.seen', { when: whenText(seen) }) : '';
}

const OS_NAMES = { windows: 'Windows', linux: 'Linux', darwin: 'macOS' }; // i18n-ignore: product names

function stateLine(computer) {
  const state = computer.online ? t('desktop.on_now') : (lastSeen(computer) || t('desktop.status_off'));
  const os = OS_NAMES[computer.os] || '';
  return os ? `${state} · ${os}` : state;
}

function computerHead(computer, back = '') {
  const agent = computer.sync;
  return `
    <div class="dsk-head">
      ${back || `<span class="dsk-pc${computer.online ? ' on' : ''}">${icon('pc')}</span>
      <div class="dsk-head-text"><strong>${escapeHtml(computer.name)}</strong>
        <small>${escapeHtml(stateLine(computer))}</small></div>`}
      ${agent && agent.folders.length && !back ? `<button class="dsk-pill-btn" type="button" data-sync-now ${canSyncNow(agent) ? '' : 'disabled'}
        title="${escapeHtml(t('desktop.check_now_hint'))}">${icon('refresh', true)}${t('desktop.check_now')}</button>` : ''}
    </div>`;
}

function computerView(computer, hours) {
  const agent = computer.sync;
  if (!agent) {
    return `
      <article class="dsk${computer.online ? '' : ' offline'}">
        ${computerHead(computer)}
        <div class="dsk-hero off">
          <div class="dsk-hero-top">
            <span class="dsk-hero-icon">${icon('folder')}</span>
            <div class="dsk-hero-text"><strong>${t('desktop.folders')}</strong><span>${t('desktop.sync_missing')}</span></div>
            <button class="btn-link" type="button" data-open-connect>${t('desktop.how_to_connect')}</button>
          </div>
        </div>
        ${aiFoot(computer.ai, hours)}
      </article>`;
  }
  const disabled = agent.online ? '' : `disabled title="${escapeHtml(t('desktop.turn_on_to_choose'))}"`;
  const folders = agent.folders.length
    ? `${heroCard(agent)}
      <section>
        <div class="dsk-section-head">
          <h4>${t('desktop.your_folders')}<small>${escapeHtml(tn('desktop.active', agent.folders.length))}</small></h4>
          <button class="dsk-add" type="button" data-add-folder ${disabled}>${icon('plus', true)}${t('desktop.add_folder')}</button>
        </div>
        <ul class="dsk-list">${agent.folders.map((folder) => folderRow(agent, folder)).join('')}</ul>
      </section>`
    : `<div class="dsk-empty">
        <span class="dsk-empty-icon">${icon('folder')}</span>
        <strong>${t('desktop.first_folder')}</strong>
        <span>${t('desktop.first_folder_hint')}</span>
        <button class="btn btn-primary" type="button" data-add-folder ${disabled}>${t('desktop.choose_folder')}</button>
      </div>`;
  return `
    <article class="dsk${agent.online ? '' : ' offline'}" data-agent="${escapeHtml(agent.device_id)}">
      ${computerHead(computer)}
      ${folders}
      ${suggestionsBlock(agent)}
      ${aiFoot(computer.ai, hours)}
    </article>`;
}

function folderSheet(computer, folder) {
  const agent = computer.sync;
  const stats = pathOf(agent, folder) || {};
  const failures = failuresOf(agent, folder);
  const failed = stats.failed || failures.length;
  const back = `<button class="dsk-pill-btn" type="button" data-close-folder>${icon('back', true)}${escapeHtml(t('desktop.back_to', { name: computer.name }))}</button>
    <span class="dsk-head-text"></span>
    <button class="dsk-switch" type="button" role="switch" aria-checked="true" data-stop-folder="${escapeHtml(folder)}"
      aria-label="${escapeHtml(t('desktop.send_folder_named', { name: folderName(folder) }))}"></button>`;
  const reasons = failures.map((f) => {
    const [title, hint] = FAILURE_TEXT[f.code] || FAILURE_TEXT.server;
    return `<li><span class="dsk-chip">${fileIcon(f.path)}</span><div>
      <b>${escapeHtml(folderName(f.path))} · ${escapeHtml(t(title))}</b>
      <span>${escapeHtml(hint ? t(hint) : f.error)}</span></div></li>`;
  }).join('');
  return `
    <article class="dsk dsk-sheet${agent.online ? '' : ' offline'}" data-agent="${escapeHtml(agent.device_id)}">
      ${computerHead(computer, back)}
      ${coverHtml(agent.covers?.[folder], 'dsk-sheet-cover')}
      <div><h4>${escapeHtml(folderName(folder))}</h4><span class="dsk-path">${escapeHtml(folder)}</span></div>
      <div class="dsk-stats">
        <div class="dsk-stat"><b>${count(stats.in_iris)}</b><span>${t('desktop.stat_in_iris')}</span></div>
        <div class="dsk-stat"><b>${count(stats.pending)}</b><span>${t('desktop.stat_queued')}</span></div>
        <div class="dsk-stat${failed ? ' bad' : ''}"><b>${count(failed)}</b><span>${t('desktop.stat_not_sent')}</span></div>
      </div>
      ${failures.length ? `<div class="dsk-fails"><strong>${escapeHtml(tn('desktop.need_attention', failures.length, { count: count(failures.length) }))}</strong><ul>${reasons}</ul></div>` : ''}
      <div class="dsk-actions">
        ${failed ? `<button class="btn btn-primary" type="button" data-sync-now ${canSyncNow(agent) ? '' : 'disabled'}>${escapeHtml(tn('desktop.retry', failed, { count: count(failed) }))}</button>` : ''}
        <button class="btn btn-subtle dsk-danger" type="button" data-stop-folder="${escapeHtml(folder)}">${t('desktop.stop_sending')}</button>
      </div>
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
            <button type="button" class="desktop-os ${os === 'windows' ? 'selected' : ''}" data-os="windows">Windows</button>
            <button type="button" class="desktop-os ${os === 'linux' ? 'selected' : ''}" data-os="linux">Linux</button>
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
  { names: ['pictures', 'imagens', 'fotos', 'photos'], label: 'desktop.common_pictures', icon: 'photos' },
  { names: ['videos', 'vídeos'], label: 'desktop.common_videos', icon: 'video' }, // i18n-ignore: folder names as computers spell them
  { names: ['music', 'músicas', 'musicas', 'música'], label: 'desktop.common_music', icon: 'music' }, // i18n-ignore: folder names as computers spell them
  { names: ['desktop', 'área de trabalho', 'area de trabalho'], label: 'desktop.common_desktop', icon: 'monitor' }, // i18n-ignore: folder names as computers spell them
  { names: ['downloads', 'transferências'], label: 'desktop.common_downloads', icon: 'download' }, // i18n-ignore: folder names as computers spell them
  { names: ['documents', 'documentos'], label: 'desktop.common_documents', icon: 'file' },
];

function waitAbortable(ms, signal) {
  if (!signal) return new Promise((resolve) => setTimeout(resolve, ms));
  if (signal.aborted) return Promise.reject(new DOMException('', 'AbortError'));
  return new Promise((resolve, reject) => {
    const onAbort = () => { clearTimeout(timer); reject(new DOMException('', 'AbortError')); };
    const timer = setTimeout(() => { signal.removeEventListener('abort', onAbort); resolve(); }, ms);
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

// Asks the computer for a folder's subfolders and waits for its answer.
async function listOnComputer(agentId, path, seconds = 40, signal = undefined) {
  const { request_id: requestId } = await call('POST', `${base(agentId)}/browse`, { path }, { signal });
  for (let attempt = 0; attempt < seconds + 5; attempt += 1) {
    await waitAbortable(attempt < 10 ? 300 : 1000, signal);
    const result = await call('GET', `${base(agentId)}/browse/${encodeURIComponent(requestId)}`, undefined, { signal });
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
    let activeController = null;
    const cancelActive = () => {
      if (activeController) { activeController.abort(); activeController = null; }
    };
    const nextSignal = () => {
      cancelActive();
      activeController = new AbortController();
      return activeController.signal;
    };
    const finish = (value) => {
      if (!finished) {
        finished = true;
        cancelActive();
        resolve(value);
      }
    };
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
      const signal = nextSignal();
      loading(t('desktop.native_opened_html', { name: `<strong>${escapeHtml(agent.name)}</strong>` }));
      try {
        const result = await listOnComputer(agent.device_id, '::pick::', 300, signal);
        if (finished || signal.aborted) return;
        if (result.path) { modal.close(); finish(result.path); return; }
        const unavailable = result.error === 'unavailable';
        await suggestions(t(unavailable ? 'desktop.native_unavailable' : 'desktop.none_chosen'), unavailable);
      } catch (err) {
        if (finished || signal.aborted || err?.name === 'AbortError') return;
        body.innerHTML = `<p class="system-warning">${escapeHtml(err.message)}</p>`;
      }
    }

    async function suggestions(note = '', nativeFailed = false) {
      const signal = nextSignal();
      loading(t('desktop.looking'));
      const home = agent.roots[0] || '';
      try {
        const listing = await listOnComputer(agent.device_id, home, 40, signal);
        if (finished || signal.aborted) return;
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
              <span aria-hidden="true"><svg class="ico ico-em" aria-hidden="true"><use href="#i-folder"/></svg></span>
              <strong>${t('desktop.native_pick')}</strong>
              <small>${escapeHtml(t('desktop.native_pick_hint', { name: agent.name }))}</small>
            </button>
            ${found.length ? `<p class="system-hint">${t('desktop.or_tap')}</p>` : ''}` : (found.length ? `<p class="system-hint">${t('desktop.tap_folder')}</p>` : '')}
          <div class="desktop-suggestions">${found.map((kind) => `
            <button type="button" class="desktop-suggestion" data-pick="${escapeHtml(kind.entry.path)}">
              <span aria-hidden="true"><svg class="ico ico-em"><use href="#i-${kind.icon}"/></svg></span>
              <strong>${escapeHtml(t(kind.label))}</strong>
              <small>${escapeHtml(mediaLabel(kind.entry.media))}</small>
            </button>`).join('')}</div>
          <button type="button" class="btn btn-subtle" data-go=""><svg class="ico" aria-hidden="true"><use href="#i-folder"/></svg> ${t(native ? 'desktop.browse_here' : 'desktop.browse_other')}</button>`;
      } catch (err) {
        if (finished || signal.aborted || err?.name === 'AbortError') return;
        body.innerHTML = `<p class="system-warning">${escapeHtml(err.message)}</p>`;
      }
    }

    async function show(path) {
      const signal = nextSignal();
      loading(t('desktop.opening'));
      try {
        const listing = await listOnComputer(agent.device_id, path, 40, signal);
        if (finished || signal.aborted) return;
        chosen = listing.path || null;
        confirm.hidden = !chosen;
        if (chosen) confirm.textContent = t('desktop.send_named', { name: folderName(chosen) });
        const up = listing.path
          ? `<button class="btn btn-subtle" type="button" data-go="${escapeHtml(listing.parent ?? '')}">← ${t('concepts.back')}</button>`
          : `<button class="btn btn-subtle" type="button" data-suggest>← ${t('desktop.common_folders')}</button>`;
        const rows = listing.entries.map((entry) => `
          <li><button class="desktop-browse-entry" type="button" data-go="${escapeHtml(entry.path)}">
            <span><svg class="ico" aria-hidden="true"><use href="#i-folder"/></svg> ${escapeHtml(entry.name)}</span><small>${entry.media ? escapeHtml(mediaLabel(entry.media)) : ''}</small>
          </button></li>`).join('');
        body.innerHTML = `
          <div class="desktop-browse-path">${up}<strong>${escapeHtml(listing.path ? folderName(listing.path) : t('desktop.this_computer'))}</strong></div>
          ${listing.error ? `<p class="system-warning">${escapeHtml(listing.error)}</p>` : ''}
          <ul class="desktop-browse-list">${rows || `<li class="system-hint">${t('desktop.no_folders_inside')}</li>`}</ul>
          <p class="system-hint">${listing.path
            ? t('desktop.open_or_send_html', { name: `<strong>${escapeHtml(folderName(listing.path))}</strong>` })
            : t('desktop.open_a_place')}</p>`;
      } catch (err) {
        if (finished || signal.aborted || err?.name === 'AbortError') return;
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

const lastSeenData = new WeakMap(); // box -> the computers it last drew
const lastHtml = new WeakMap();

// The folder a box has open, if it still exists: {device, folder}.
function openFolder(box, computers) {
  if (!box.dataset.showFolder) return null;
  const open = JSON.parse(box.dataset.showFolder);
  const computer = computers.find((c) => c.sync?.device_id === open.device && c.sync.folders.includes(open.folder));
  if (!computer) delete box.dataset.showFolder;
  return computer ? { computer, folder: open.folder } : null;
}

const CONNECT = '::connect::'; // the menu entry that connects another computer

// The side menu, as the desktop apps have it: one entry per computer, then "connect another".
function sideMenu(box, computers, current) {
  const item = (key, inner) => `
    <li><button class="dsk-nav-item" type="button" data-pick-computer="${escapeHtml(key)}"
      ${key === current ? 'aria-current="page"' : ''}>${inner}</button></li>`;
  const brand = box.dataset.window
    ? `<div class="dsk-nav-brand"><span class="eyebrow">${t('desktop.kicker')}</span>
        <h3 id="dsk-window-title">${t('desktop.window_title')}</h3>
        <p>${t('desktop.window_lead')}</p></div>` : '';
  return `
    <nav class="dsk-nav" aria-label="${escapeHtml(t('desktop.kicker'))}">
      ${brand}
      <ul>${computers.map((c) => item(c.key, `
        <span class="dsk-pc${c.online ? ' on' : ''}">${icon('pc', true)}</span>
        <span class="dsk-nav-text"><strong>${escapeHtml(c.name)}</strong><small>${escapeHtml(stateLine(c))}</small></span>`)).join('')}
      </ul>
      <ul class="dsk-nav-foot">${item(CONNECT, `
        <span class="dsk-pc add">${icon('plus', true)}</span>
        <span class="dsk-nav-text"><strong>${t('desktop.connect_another')}</strong></span>`)}
      </ul>
    </nav>`;
}

function connectPage() {
  return `
    <article class="dsk">
      <div class="dsk-head"><span class="dsk-pc add">${icon('plus')}</span>
        <div class="dsk-head-text"><strong>${t('desktop.connect_another')}</strong></div></div>
      ${wizard(false)}
    </article>`;
}

function render(box) {
  const { computers = [], hours = {} } = lastSeenData.get(box) || {};
  let html;
  if (!computers.length) {
    html = wizard(true);
  } else {
    if (box.dataset.computer !== CONNECT && !computers.some((c) => c.key === box.dataset.computer)) {
      box.dataset.computer = computers[0].key;
    }
    const current = box.dataset.computer;
    const computer = computers.find((c) => c.key === current);
    const open = openFolder(box, computers);
    const main = !computer
      ? connectPage()
      : open && open.computer === computer
        ? folderSheet(computer, open.folder)
        : computerView(computer, hours);
    html = `<div class="dsk-shell">${sideMenu(box, computers, current)}<div class="dsk-main">${main}</div></div>`;
  }
  // Redrawn every few seconds: only when something changed, so pictures do not blink.
  if (html === lastHtml.get(box) && box.firstElementChild) return;
  lastHtml.set(box, html);
  const focused = document.activeElement?.closest?.('[data-pick-computer]')?.dataset.pickComputer;
  const scroll = box.querySelector('.dsk-main')?.scrollTop || 0;
  box.innerHTML = html;
  const main = box.querySelector('.dsk-main');
  if (main) main.scrollTop = scroll;
  if (focused !== undefined) box.querySelector(`[data-pick-computer="${CSS.escape(focused)}"]`)?.focus();
}

function isBoxVisible(box) {
  if (!box || !box.isConnected || document.hidden || box.closest('[hidden]')) return false;
  const tabPane = box.closest('.tab-pane');
  return !tabPane || tabPane.classList.contains('active');
}

// Draws the computers (or the "connect a computer" steps) into ``box``: the
// settings section, or the window opened from Importar, Organizar or Início.
export async function loadDesktopFolders(box = document.getElementById('desktop-agents')) {
  if (!box || !box.isConnected) return;
  clearTimeout(refreshTimers.get(box));
  if (document.hidden) return;
  const tabPane = box.closest('.tab-pane');
  if (tabPane && !tabPane.classList.contains('active')) return;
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
      const joined = computers.find((c) => c.sync === fresh);
      if (joined) box.dataset.computer = joined.key;
      toast(t('desktop.computer_connected', { name: fresh.name }), 'success');
      setTimeout(() => addFolder(fresh, box).catch((err) => toast(t('common.error', { message: err.message }), 'error')), 300);
    }
  }
  lastSeenData.set(box, { computers, hours });
  const openWizard = box.querySelector('.desktop-wizard:not([hidden])') && waitingForComputer;
  if (!openWizard) render(box);
  clearTimeout(refreshTimers.get(box));
  if (isBoxVisible(box) && (computers.length || waitingForComputer)) {
    refreshTimers.set(box, setTimeout(() => loadDesktopFolders(box), waitingForComputer ? 3000 : 5000));
  }
}

// Back from another browser tab: every box on screen picks up where it stopped
// (the settings section and the "Backup e sincronização" window alike).
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  document.querySelectorAll('.desktop-agents').forEach((box) => {
    if (isBoxVisible(box)) loadDesktopFolders(box);
  });
});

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
  box.addEventListener('keydown', (event) => {
    const item = event.target.closest('[data-pick-computer]');
    if (!item || !['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return; // i18n-ignore: key names
    const items = [...box.querySelectorAll('[data-pick-computer]')];
    const at = items.indexOf(item);
    const next = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: items.length - 1 }[event.key]; // i18n-ignore: key names
    items[(next + items.length) % items.length]?.focus();
    event.preventDefault();
  });
  box.addEventListener('click', async (event) => {
    const pick = event.target.closest('[data-pick-computer]');
    if (pick || event.target.closest('[data-open-connect]')) {
      box.dataset.computer = pick ? pick.dataset.pickComputer : CONNECT;
      delete box.dataset.showFolder;
      render(box);
      box.querySelector('.dsk-main')?.scrollTo?.(0, 0);
      return;
    }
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
    const openButton = event.target.closest('[data-show-folder]');
    if (openButton) {
      box.dataset.showFolder = JSON.stringify({ device: card.dataset.agent, folder: openButton.dataset.showFolder });
      render(box);
      box.scrollIntoView?.({ block: 'nearest' });
      return;
    }
    if (event.target.closest('[data-close-folder]')) {
      delete box.dataset.showFolder;
      render(box);
      return;
    }
    try {
      const agent = (await listAgents()).find((a) => a.device_id === card.dataset.agent);
      if (!agent) return;
      const stop = event.target.closest('[data-stop-folder]');
      const start = event.target.closest('[data-start-folder]');
      if (event.target.closest('[data-add-folder]')) {
        await addFolder(agent, box);
      } else if (stop) {
        const folder = stop.dataset.stopFolder;
        const ok = await confirmModal(
          t('desktop.stop_confirm', { name: folderName(folder) }),
          { kicker: agent.name, title: t('desktop.stop_title'), confirmLabel: t('desktop.stop') });
        if (!ok) return;
        await call('PUT', `${base(agent.device_id)}/folders`, { folders: agent.folders.filter((f) => f !== folder) });
        delete box.dataset.showFolder;
        await loadDesktopFolders(box);
      } else if (start) {
        const folder = start.dataset.startFolder;
        if (!agent.folders.includes(folder)) {
          await call('PUT', `${base(agent.device_id)}/folders`, { folders: [...agent.folders, folder] });
          toast(t('desktop.folder_added', { name: folderName(folder) }), 'success');
        }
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
  if (document.querySelector('.dsk-window')) return;
  const opener = document.activeElement;
  const overlay = document.createElement('div');
  overlay.className = 'app-modal dsk-window-overlay';
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', t('desktop.window_title'));
  overlay.innerHTML = `
    <div class="dsk-window">
      <button class="dsk-window-close" type="button" aria-label="${escapeHtml(t('common.close'))}">${icon('close')}</button>
      <div class="desktop-agents" data-window="true"></div>
    </div>`;
  const box = overlay.querySelector('.desktop-agents');
  document.body.appendChild(overlay);
  const close = () => {
    document.removeEventListener('keydown', onKey, true);
    clearTimeout(refreshTimers.get(box));
    overlay.remove();
    loadDesktopFolders();
    opener?.focus?.();
  };
  // Escape closes the window, unless a dialog opened over it (a folder picker, a confirmation).
  function onKey(event) {
    const modals = document.querySelectorAll('.app-modal');
    if (event.key === 'Escape' && modals[modals.length - 1] === overlay) { event.stopPropagation(); close(); }
  }
  document.addEventListener('keydown', onKey, true);
  overlay.querySelector('.dsk-window-close').addEventListener('click', close);
  overlay.addEventListener('click', (event) => { if (event.target === overlay) close(); });
  bindDesktopFolders(box);
  overlay.querySelector('.dsk-window-close').focus();
  loadDesktopFolders(box).then(() => box.querySelector('[aria-current="page"]')?.focus());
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
      <span aria-hidden="true"><svg class="ico ico-em" aria-hidden="true"><use href="#i-laptop"/></svg></span>
      <strong>${t('add.computer')}</strong>
      <small>${t('add.computer_hint')}</small>
    </button>` : ''}
    <button type="button" class="add-media-choice" data-go-tab="system" data-go-target="import-section">
      <span aria-hidden="true"><svg class="ico ico-em" aria-hidden="true"><use href="#i-upload"/></svg></span>
      <strong>${t('add.now')}</strong>
      <small>${t('add.now_hint')}</small>
    </button>
    ${accounts ? `<button type="button" class="add-media-choice" data-go-tab="system" data-go-target="devices-panel">
      <span aria-hidden="true"><svg class="ico ico-em" aria-hidden="true"><use href="#i-phone"/></svg></span>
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
