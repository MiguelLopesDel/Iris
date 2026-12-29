import {
  browseFilesystem,
  createUser,
  createCollectionFromSuggestion,
  createSnapshot,
  exportMedia,
  fetchInfo,
  getBackupConfig,
  getImportStatus,
  getImportSuggestions,
  getBackupStatus,
  getInstanceSettings,
  listSnapshots,
  reconcileMedia,
  resetInstanceSetting,
  restoreSnapshot,
  saveBackupConfig,
  saveInstanceSettings,
  startBackup,
  startImport,
  updateSettings,
  escapeHtml,
} from './api.js?v=75';
import { confirmModal } from './ui.js?v=20';
import { loadDevices } from './devices.js?v=17';
import { bindDesktopFolders, loadDesktopFolders } from './desktop_folders.js?v=25';
import { bindPairingAuthority, loadComputerTrust, loadPairingAuthority, showPairing } from './pairing.js?v=19';
import { uploadFiles } from './web_upload.js?v=4';
import { bindSettingsNav, loadAdminAi, loadMyAi, syncAiModeCards, syncSettingsNav } from './settings_ai.js?v=27';
import { loadUpdates } from './updates.js?v=19';
const { t, tn } = window.irisI18n;
const label = (map, value) => (map[value] ? t(map[value]) : value);

let initialized = false;
let importPoll = null;
let previousImportStatus = null;
let systemInfo = null;
let accountUpload = null;
let waitingUpload = []; // dropped while another upload runs; sent right after it

export function initSystem() {
  bindSettingsNav();
  loadSystemInfo().then((info) => {
    if (!info) return;
    systemInfo = info;
    document.getElementById('devices-panel').hidden = !info.multiuser;
    document.getElementById('desktop-folders-panel').hidden = !info.multiuser;
    document.querySelectorAll('[data-account-import]').forEach((element) => {
      element.hidden = !info.multiuser;
    });
    if (info.multiuser) {
      loadDevices();
      bindDesktopFolders();
      loadDesktopFolders();
    }
    if (info.capabilities?.host_administration) {
      loadBackupSection();
      browseFolder(document.getElementById('import-folder').value);
    }
    pollImportStatus();
    loadComputerTrust();
    if (info.multiuser) loadMyAi();
    if (info.multiuser && info.current_user?.is_admin) {
      loadInstanceSettings();
      loadPairingAuthority();
      loadAdminAi();
      loadUpdates();
    }
    syncSettingsNav();
  });
  if (initialized) return;
  initialized = true;

  document.getElementById('system-save').addEventListener('click', saveSettings);
  document.getElementById('folder-go').addEventListener('click', () => {
    browseFolder(document.getElementById('import-folder').value);
  });
  document.getElementById('folder-up').addEventListener('click', async () => {
    const data = await browseFilesystem(document.getElementById('import-folder').value);
    browseFolder(data.parent);
  });
  document.getElementById('import-start').addEventListener('click', runImport);
  document.getElementById('import-stop').addEventListener('click', () => accountUpload?.abort());
  document.getElementById('pairing-open').addEventListener('click', showPairing);
  bindPairingAuthority();
  document.getElementById('backup-config-save').addEventListener('click', saveBackupSettings);
  document.getElementById('snapshot-now').addEventListener('click', runSnapshot);
  document.getElementById('media-reconcile').addEventListener('click', runReconcile);
  document.getElementById('media-export').addEventListener('click', runExport);
  document.getElementById('account-create').addEventListener('click', createAccount);
  bindSettingsSections();
}

async function loadSystemInfo() {
  const health = document.getElementById('system-health');
  try {
    const info = await fetchInfo();
    const hostAdministration = !!info.capabilities?.host_administration;
    document.querySelectorAll('[data-host-only]').forEach((element) => {
      element.hidden = !hostAdministration;
    });
    // The server-folder import and its indexing knobs drive the old /api/import;
    // with accounts, uploads go through the sync protocol and ignore them.
    document.querySelectorAll('[data-host-import]').forEach((element) => {
      element.hidden = !hostAdministration || !!info.multiuser;
    });
    if (hostAdministration) {
      const dbSelect = document.getElementById('system-db');
      const activePath = info.db_path;
      const databases = [...new Set([activePath, ...(info.databases || [])])];
      dbSelect.innerHTML = databases.map(path =>
        `<option value="${escapeHtml(path)}"${path === activePath ? ' selected' : ''}>${escapeHtml(path)}</option>`
      ).join('');
      document.getElementById('system-media-root').value = info.media_root || 'media';
      document.getElementById('system-model').value = info.model_name || '';
    }
    const administrator = !!(info.multiuser && info.current_user?.is_admin);
    document.getElementById('account-management').hidden = !administrator;
    document.getElementById('instance-settings').hidden = !administrator;
    document.getElementById('pairing-settings').hidden = !administrator;
    document.getElementById('backup-settings').hidden = !administrator;
    document.getElementById('update-settings').hidden = !administrator;
    document.getElementById('ai-settings').hidden = !administrator;
    const privateHealth = document.getElementById('private-library-health');
    privateHealth.hidden = hostAdministration;
    privateHealth.innerHTML = tn('system.library_items_html', info.total_records, { count: `<strong>${info.total_records}</strong>` })
      + (info.capabilities?.semantic_search ? '' : ` · ${t('system.no_ai_search')}`);
    if (hostAdministration) {
      health.innerHTML = tn('system.indexed_html', info.total_records, { count: `<strong>${info.total_records}</strong>` })
        + (info.missing_count ? ` · <span class="danger-text">${tn('system.missing', info.missing_count)}</span>` : ` · ${t('system.files_available')}`);
    }
    return info;
  } catch (error) {
    health.textContent = t('common.error', { message: error.message });
    return null;
  }
}

async function createAccount() {
  const status = document.getElementById('account-status');
  const button = document.getElementById('account-create');
  button.disabled = true;
  try {
    const result = await createUser({
      username: document.getElementById('account-username').value,
      display_name: document.getElementById('account-display-name').value,
      password: document.getElementById('account-password').value,
    });
    status.textContent = t('system.account_created', { name: result.user.display_name || result.user.username });
    document.getElementById('account-password').value = '';
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  } finally {
    button.disabled = false;
  }
}

async function saveSettings() {
  const button = document.getElementById('system-save');
  const health = document.getElementById('system-health');
  button.disabled = true;
  health.textContent = t('system.reloading');
  try {
    const result = await updateSettings({
      db_path: document.getElementById('system-db').value,
      media_root: document.getElementById('system-media-root').value,
      model_name: document.getElementById('system-model').value,
    });
    health.textContent = tn('system.loaded', result.total_records);
    window.location.reload();
  } catch (error) {
    health.textContent = t('common.error', { message: error.message });
  } finally {
    button.disabled = false;
  }
}

async function browseFolder(path) {
  const list = document.getElementById('folder-list');
  list.innerHTML = `<span class="filter-empty">${t('system.loading_folders')}</span>`;
  try {
    const data = await browseFilesystem(path || '');
    document.getElementById('import-folder').value = data.path;
    list.innerHTML = data.directories.length
      ? data.directories.map(directory =>
          `<button class="folder-entry" type="button" data-path="${escapeHtml(directory.path)}">${escapeHtml(directory.name)}</button>`
        ).join('')
      : `<span class="filter-empty">${t('system.no_subfolders')}</span>`;
    list.querySelectorAll('.folder-entry').forEach(button => {
      button.addEventListener('click', () => browseFolder(button.dataset.path));
    });
  } catch (error) {
    list.textContent = t('common.error', { message: error.message });
  }
}

async function runImport() {
  if (systemInfo?.multiuser) {
    runAccountUpload();
    return;
  }
  const status = document.getElementById('import-status');
  const button = document.getElementById('import-start');
  const form = new FormData();
  form.append(
    'folder',
    document.getElementById('import-use-folder').checked
      ? document.getElementById('import-folder').value
      : ''
  );
  Array.from(document.getElementById('import-files').files).forEach(file => form.append('files', file));
  form.append('recursive', document.getElementById('import-recursive').checked);
  form.append('library_name', document.getElementById('import-library').value);
  form.append('library_root', document.getElementById('import-library-root').value);
  form.append('copy_to_library', document.getElementById('import-copy').checked);
  form.append('batch_size', document.getElementById('import-batch').value);
  form.append('device', document.getElementById('import-device').value);
  form.append('caption_model', document.getElementById('import-caption').value);
  form.append('whisper_model', document.getElementById('import-whisper').value);
  form.append('low_resource', document.getElementById('import-low-resource').checked);

  button.disabled = true;
  status.textContent = t('system.import_sending');
  try {
    await startImport(form);
    pollImportStatus(true);
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
    button.disabled = false;
  }
}

function isSystemTabVisible() {
  if (document.hidden) return false;
  const pane = document.getElementById('tab-system');
  return !pane || pane.classList.contains('active');
}

async function pollImportStatus(immediate = false) {
  if (importPoll) clearTimeout(importPoll);
  if (accountUpload) return; // the upload owns the status line while it runs
  if (!document.getElementById('import-status')) return;
  if (!immediate && !isSystemTabVisible()) return;
  try {
    const job = await getImportStatus();
    const status = document.getElementById('import-status');
    const button = document.getElementById('import-start');
    const progress = job.total ? ` ${Math.min(job.done + 1, job.total)}/${job.total}` : '';
    const reviewHint = (['completed', 'interrupted'].includes(job.status) && job.quarantined)
      ? ` — ${t('system.see_review')}`
      : '';
    status.textContent = job.status === 'idle'
      ? t('system.no_import')
      : `${job.message || job.status}${progress}${job.current ? ` · ${job.current}` : ''}${reviewHint}`;
    button.disabled = ['queued', 'running'].includes(job.status);
    // Don't reload on "import anyway" jobs from the review panel — that would
    // interrupt the user clicking through items. Only the main import reloads.
    if (['queued', 'running'].includes(previousImportStatus) && job.status === 'completed' && !job.forced) {
      handleImportComplete(job);
    }
    previousImportStatus = job.status;
    if (['queued', 'running'].includes(job.status) && isSystemTabVisible()) {
      importPoll = setTimeout(pollImportStatus, immediate ? 250 : 1200);
    }
  } catch (error) {
    document.getElementById('import-status').textContent = t('common.error', { message: error.message });
  }
}

const number = new Intl.NumberFormat(window.irisI18n.locale());

function formatSize(bytes) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return `${value.toLocaleString(window.irisI18n.locale(), { maximumFractionDigits: unit > 1 ? 1 : 0 })} ${units[unit]}`;
}

function warnBeforeLeaving(event) {
  event.preventDefault();
  event.returnValue = '';
}

function renderUploadProgress(stats) {
  const parts = [];
  if (stats.done < stats.total && stats.sentBytes === 0 && stats.hashedBytes < stats.totalBytes) {
    parts.push(t('system.upload_reading', { done: formatSize(stats.hashedBytes), total: formatSize(stats.totalBytes) }));
  } else {
    parts.push(t('system.upload_files', { done: number.format(stats.done), total: number.format(stats.total) }));
  }
  if (stats.bytesPerSecond > 0 && stats.done < stats.total) parts.push(`${formatSize(stats.bytesPerSecond)}/s`);
  if (stats.duplicates) parts.push(t('system.upload_duplicates', { count: number.format(stats.duplicates) }));
  if (stats.resumedBytes) parts.push(t('system.upload_resumed', { size: formatSize(stats.resumedBytes) }));
  if (stats.failed.length) parts.push(t('ai.failed_count', { count: number.format(stats.failed.length) }));
  document.getElementById('import-status').textContent = parts.join(' · ');

  const failures = document.getElementById('import-failures');
  failures.hidden = !stats.failed.length;
  if (stats.failed.length) {
    failures.querySelector('summary').textContent = tn('system.see_failed', stats.failed.length, { count: number.format(stats.failed.length) });
    failures.querySelector('ul').innerHTML = stats.failed
      .map((item) => `<li>${escapeHtml(item.name)}: ${escapeHtml(item.message)}</li>`).join('');
  }
}

/* Files dropped anywhere on the page (see app.js) go through the same upload
   as the picker: put in its input, so a retry with the button resends them.
   Only an account library takes uploads; returns false where it does not. */
export async function uploadDroppedFiles(files) {
  const info = systemInfo || await fetchInfo().catch(() => null);
  if (!info?.multiuser || !files.length) return false;
  const picker = document.getElementById('import-files');
  const transfer = new DataTransfer();
  // During an upload the files join the ones already chosen: a retry with the
  // button resends all of them, and a second upload never runs beside the first.
  for (const file of [...(accountUpload ? picker.files : []), ...files]) transfer.items.add(file);
  picker.files = transfer.files;
  if (accountUpload) {
    waitingUpload.push(...files);
    return true;
  }
  document.getElementById('import-folder-files').value = '';
  runAccountUpload();
  return true;
}

async function runAccountUpload(dropped = null) {
  const status = document.getElementById('import-status');
  const button = document.getElementById('import-start');
  const stopButton = document.getElementById('import-stop');
  const files = dropped || [
    ...document.getElementById('import-files').files,
    ...document.getElementById('import-folder-files').files,
  ];
  if (!files.length) {
    status.textContent = t('system.choose_files');
    return;
  }
  const upload = new AbortController();
  accountUpload = upload;
  button.disabled = true;
  stopButton.hidden = false;
  window.addEventListener('beforeunload', warnBeforeLeaving);
  try {
    const result = await uploadFiles(files, { onProgress: renderUploadProgress, signal: upload.signal });
    renderUploadProgress(result);
    const summary = t('system.upload_sent', { count: number.format(result.sent) })
      + (result.duplicates ? ` · ${t('system.upload_duplicates', { count: number.format(result.duplicates) })}` : '')
      + (result.resumedBytes ? ` · ${t('system.upload_resumed', { size: formatSize(result.resumedBytes) })}` : '')
      + (result.failed.length ? ` · ${t('ai.failed_count', { count: number.format(result.failed.length) })}` : '');
    status.textContent = result.stoppedReason
      ? t('system.upload_stopped', { reason: result.stoppedReason, summary })
      : t('system.upload_done', { summary });
    if (result.sent) {
      const reload = document.createElement('button');
      reload.className = 'btn btn-subtle';
      reload.type = 'button';
      reload.textContent = t('system.refresh_gallery');
      reload.addEventListener('click', () => window.location.reload());
      status.append(' ', reload);
    }
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  } finally {
    window.removeEventListener('beforeunload', warnBeforeLeaving);
    accountUpload = null;
    button.disabled = false;
    stopButton.hidden = true;
  }
  const next = waitingUpload;
  waitingUpload = [];
  if (next.length && !upload.signal.aborted) runAccountUpload(next);
}

// On a finished import, offer to group the new media into collections based on the
// metadata we read (date / app / location / device). The modal owns the reload so the
// user gets to confirm before the page refreshes.
async function handleImportComplete(job) {
  let suggestions = [];
  try {
    const data = await getImportSuggestions(job.id || '');
    suggestions = data.suggestions || [];
  } catch (_) { /* suggestions are best-effort */ }

  if (suggestions.length) {
    showSuggestionModal(suggestions);
    return;
  }
  if (job.quarantined) window.location.hash = 'system';
  setTimeout(() => window.location.reload(), 800);
}

const DIMENSION_LABELS = {
  date: 'system.dim_date', source_app: 'system.dim_app', location: 'detail.md_place', device: 'detail.md_device',
};

export function showSuggestionModal(suggestions) {
  const overlay = document.createElement('div');
  overlay.className = 'suggest-modal';
  overlay.innerHTML = `
    <div class="suggest-card">
      <header>
        <h3>${t('system.suggest_title')}</h3>
        <p>${t('system.suggest_lead')}</p>
      </header>
      <div class="suggest-list"></div>
      <footer>
        <span class="suggest-status"></span>
        <div class="suggest-actions">
          <button class="btn btn-subtle" data-act="skip">${t('system.not_now')}</button>
          <button class="btn btn-primary" data-act="create">${t('system.create_selected')}</button>
        </div>
      </footer>
    </div>`;

  const list = overlay.querySelector('.suggest-list');
  suggestions.forEach((sug, i) => {
    const row = document.createElement('label');
    row.className = 'suggest-row';
    row.innerHTML = `
      <input type="checkbox" class="suggest-check" data-i="${i}" checked>
      <span class="suggest-badge">${label(DIMENSION_LABELS, sug.dimension)}</span>
      <input type="text" class="suggest-name" data-i="${i}" value="${escapeHtml(sug.name)}">
      <span class="suggest-count">${tn('common.items', sug.count)}</span>`;
    list.appendChild(row);
  });

  const close = () => { overlay.remove(); window.location.reload(); };
  overlay.querySelector('[data-act="skip"]').addEventListener('click', close);
  overlay.querySelector('[data-act="create"]').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    const statusEl = overlay.querySelector('.suggest-status');
    let created = 0;
    const failures = [];
    for (let i = 0; i < suggestions.length; i++) {
      const check = overlay.querySelector(`.suggest-check[data-i="${i}"]`);
      if (!check.checked) continue;
      const name = overlay.querySelector(`.suggest-name[data-i="${i}"]`).value.trim();
      if (!name) continue;
      statusEl.textContent = t('system.creating', { name });
      try {
        await createCollectionFromSuggestion(name, suggestions[i].db_ids);
        created += 1;
        check.checked = false;
      } catch (err) {
        failures.push(t('system.create_failed', { name, message: err.message }));
      }
    }
    if (failures.length) {
      statusEl.textContent = failures.join(' · ');
      btn.disabled = false;
      return;
    }
    statusEl.textContent = tn('system.albums_created', created);
    setTimeout(close, 700);
  });

  document.body.appendChild(overlay);
}

function formatBytes(bytes) {
  if (!bytes) return '0 MB';
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

async function loadBackupSection() {
  try {
    const cfg = await getBackupConfig();
    document.getElementById('backup-dir').value = cfg.backup_dir || '';
    document.getElementById('backup-auto').checked = !!cfg.backup_auto;
    document.getElementById('backup-keep').value = cfg.backup_keep_last || 10;
    const status = document.getElementById('backup-config-status');
    if (!cfg.backup_dir) {
      status.textContent = t('system.backup_no_dest');
    } else if (!cfg.dir_ok) {
      status.textContent = `⚠ ${cfg.error || t('system.backup_dest_down')}`;
    } else {
      status.textContent = (cfg.warnings && cfg.warnings.length) ? `⚠ ${cfg.warnings[0]}` : t('system.backup_dest_ok');
    }
  } catch (error) {
    document.getElementById('backup-config-status').textContent = t('common.error', { message: error.message });
  }
  await loadSnapshots();
}

async function saveBackupSettings() {
  const status = document.getElementById('backup-config-status');
  status.textContent = t('common.saving');
  try {
    const res = await saveBackupConfig({
      backupDir: document.getElementById('backup-dir').value.trim(),
      backupAuto: document.getElementById('backup-auto').checked,
      keepLast: Number(document.getElementById('backup-keep').value) || 10,
    });
    status.textContent = (res.warnings && res.warnings.length) ? t('system.saved_warning', { warning: res.warnings[0] }) : t('system.saved_ok');
    await loadSnapshots();
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  }
}

async function loadSnapshots() {
  const list = document.getElementById('snapshot-list');
  try {
    const data = await listSnapshots();
    if (!data.configured) {
      list.innerHTML = `<span class="filter-empty">${t('system.backup_need_dest')}</span>`;
      return;
    }
    if (!data.snapshots.length) {
      list.innerHTML = `<span class="filter-empty">${t('system.no_snapshots')}</span>`;
      return;
    }
    list.innerHTML = data.snapshots.map(snapshotRow).join('');
    list.querySelectorAll('[data-restore]').forEach(btn => {
      btn.addEventListener('click', () => runRestoreSnapshot(btn.dataset.restore, btn.dataset.mode));
    });
  } catch (error) {
    list.innerHTML = `<span class="filter-empty">${escapeHtml(t('common.error', { message: error.message }))}</span>`;
  }
}

function snapshotRow(s) {
  const when = (s.created_at || '').replace('T', ' ').replace(/(\+.*|Z)$/, '');
  const reason = s.reason ? ` · ${escapeHtml(s.reason)}` : '';
  const count = (s.meme_count != null) ? ` · ${tn('common.items', s.meme_count)}` : '';
  const corrupt = s.corrupt ? ` · ⚠ ${t('system.corrupt')}` : '';
  return `
    <div class="snapshot-row">
      <div class="snapshot-meta">
        <strong>${escapeHtml(when || s.id)}</strong>
        <span>${escapeHtml(formatBytes(s.size_bytes))}${reason}${count}${corrupt}</span>
      </div>
      <div class="snapshot-actions">
        <a class="btn btn-subtle" href="/api/backup/snapshots/${encodeURIComponent(s.id)}/download"
          download="${escapeHtml(s.id)}">${t('detail.download')}</a>
        <button class="btn btn-subtle" data-restore="${escapeHtml(s.id)}" data-mode="overlay">${t('trash.restore')}</button>
        <button class="btn btn-danger" data-restore="${escapeHtml(s.id)}" data-mode="mirror">${t('system.restore_mirror')}</button>
      </div>
    </div>`;
}

async function runSnapshot() {
  const status = document.getElementById('snapshot-status');
  status.textContent = t('system.snapshot_creating');
  try {
    const res = await createSnapshot('manual');
    status.textContent = t('system.snapshot_created', { size: formatBytes(res.snapshot.size_bytes) });
    await loadSnapshots();
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  }
}

async function runRestoreSnapshot(id, mode) {
  const label = mode === 'mirror'
    ? t('system.restore_mirror_confirm')
    : t('system.restore_confirm');
  const ok = await confirmModal(label, { kicker: t('system.kicker'), title: t('system.confirm_title'), confirmLabel: t('common.continue'), danger: true });
  if (!ok) return;
  const status = document.getElementById('snapshot-status');
  status.textContent = t('system.restoring');
  try {
    await restoreSnapshot(id, mode);
    status.textContent = t('system.restored');
    setTimeout(() => window.location.reload(), 800);
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  }
}

async function runReconcile() {
  const status = document.getElementById('media-status');
  status.textContent = t('system.reconciling');
  try {
    const res = await reconcileMedia();
    status.textContent = t('system.reconciled', { present: res.present, total: res.total, relinked: res.relinked.length, missing: res.missing.length });
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  }
}

async function runExport() {
  const status = document.getElementById('media-status');
  const okExport = await confirmModal(t('system.export_confirm'), { kicker: t('system.kicker'), title: t('system.export_title'), confirmLabel: t('system.export') });
  if (!okExport) return;
  status.textContent = t('system.exporting');
  try {
    const res = await exportMedia();
    status.textContent = t('system.exported', { files: res.files, size: formatBytes(res.bytes), path: res.path });
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  }
}

// ── Instance settings (administrators) ────────────────────────────────────
// Every field declares the setting it edits (data-setting) and, optionally, a
// display scale (data-scale, e.g. bytes shown as GiB). Saving a section sends
// only the fields that changed, so untouched ones keep following .env.

const SOURCE_LABELS = { interface: 'system.source_interface', env: 'system.source_env', default: 'system.source_default' };
const STRATEGY_LABELS = { reflink: 'system.strategy_reflink', hardlink: 'system.strategy_hardlink', copy: 'system.strategy_copy', auto: 'system.strategy_auto' };

let instanceState = null;
let backupPoll = null;

function scaleOf(input) {
  return Number(input.dataset.scale || 1);
}

function displayValue(input, value) {
  // Lists are stored space-separated and edited one per line.
  if (input.tagName === 'TEXTAREA') return String(value).split(/\s+/).filter(Boolean).join('\n');
  const scaled = Number(value) / scaleOf(input);
  if (input.type !== 'number') return String(value);
  return Number.isInteger(scaled) ? String(scaled) : scaled.toFixed(2);
}

const GPU_REASONS = {
  cpu_image: 'system.gpu_cpu_image',
  not_visible: 'system.gpu_not_visible',
};

function renderGpuStatus(gpu) {
  const report = document.getElementById('instance-gpu-report');
  if (!report || !gpu) return;
  report.textContent = gpu.available
    ? `${t('system.gpu_found', { name: gpu.name || 'NVIDIA' })} · ${t(gpu.in_use ? 'system.gpu_in_use' : 'system.gpu_idle')}`
    : t(GPU_REASONS[gpu.reason] || 'system.gpu_none');
}

function renderInstanceSettings(state) {
  instanceState = state;
  const { settings, storage } = state;
  renderGpuStatus(state.gpu);
  const yes = (flag) => t(flag ? 'common.yes' : 'common.no');
  document.getElementById('instance-storage-report').textContent =
    t('system.storage_report', { fs: storage.filesystem, reflink: yes(storage.reflink), hardlink: yes(storage.hardlink), strategy: label(STRATEGY_LABELS, storage.strategy) });
  const warning = document.getElementById('instance-storage-warning');
  warning.hidden = !storage.warning;
  warning.textContent = storage.warning
    ? t('system.storage_fallback', { warning: storage.warning })
    : '';
  // Offer only what this disk can actually do (the server re-checks anyway).
  const select = document.getElementById('instance-space-storage');
  select.querySelector('option[value="reflink"]').disabled = !storage.reflink;
  select.querySelector('option[value="hardlink"]').disabled = !storage.hardlink;

  document.querySelectorAll('[data-setting]').forEach((input) => {
    const setting = settings[input.dataset.setting];
    if (setting) input.value = displayValue(input, setting.value);
  });
  syncAiModeCards();
  document.querySelectorAll('[data-source-for]').forEach((element) => {
    const key = element.dataset.sourceFor;
    const setting = settings[key];
    if (!setting) return;
    // Only a value someone changed says where it comes from; the default says nothing.
    if (setting.source === 'default') {
      element.textContent = '';
      return;
    }
    const fallback = t(setting.env_value !== null ? 'system.use_env' : 'system.use_default');
    element.innerHTML = escapeHtml(label(SOURCE_LABELS, setting.source))
      + (setting.source === 'interface'
        ? ` · <button type="button" class="link-button" data-reset-setting="${escapeHtml(key)}">${fallback}</button>`
        : '');
  });
}

async function loadInstanceSettings() {
  try {
    renderInstanceSettings(await getInstanceSettings());
  } catch (error) {
    document.querySelectorAll('[data-settings-status]').forEach((status) => {
      status.textContent = t('common.error', { message: error.message });
    });
  }
  loadBackupStatus();
}

function changedSettings(section) {
  const changed = {};
  for (const input of section.querySelectorAll('[data-setting]')) {
    const key = input.dataset.setting;
    let value = input.value.trim();
    if (input.tagName === 'TEXTAREA') value = value.split(/\s+/).filter(Boolean).join(' ');
    if (input.type === 'number') {
      if (value === '' || Number.isNaN(Number(value))) throw new Error(t('system.fill_numbers'));
      value = Math.round(Number(value) * scaleOf(input));
    }
    if (String(instanceState?.settings[key]?.value) !== String(value)) changed[key] = value;
  }
  return changed;
}

async function saveSettingsSection(section) {
  const status = section.querySelector('[data-settings-status]');
  const button = section.querySelector('[data-save-settings]');
  let changed;
  try {
    changed = changedSettings(section);
  } catch (error) {
    status.textContent = error.message;
    return;
  }
  if (!Object.keys(changed).length) {
    status.textContent = t('system.nothing_changed');
    return;
  }
  button.disabled = true;
  status.textContent = t('common.saving');
  try {
    renderInstanceSettings(await saveInstanceSettings(changed));
    status.textContent = t('system.settings_saved');
    loadBackupStatus();
    if (section.id === 'ai-settings') loadAdminAi();
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  } finally {
    button.disabled = false;
  }
}

async function resetSetting(section, key) {
  const status = section.querySelector('[data-settings-status]');
  try {
    renderInstanceSettings(await resetInstanceSetting(key));
    status.textContent = t('system.setting_reset');
    loadBackupStatus();
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  }
}

function bindSettingsSections() {
  document.querySelectorAll('[data-settings-section]').forEach((section) => {
    section.addEventListener('click', (event) => {
      if (event.target.closest('[data-save-settings]')) saveSettingsSection(section);
      const key = event.target.closest('[data-reset-setting]')?.dataset.resetSetting;
      if (key) resetSetting(section, key);
    });
    // A choice is saved as soon as it is made; a typed value when its field is left.
    section.addEventListener('change', async (event) => {
      const input = event.target.closest('[data-setting]');
      if (!input) return;
      if (input.dataset.setting === 'ai_model_next' && input.value
          && !(await confirmModal(t('settings.switch_model_confirm'), { title: t('ai.migrate_to_siglip'), confirmLabel: t('settings.switch_model') }))) {
        input.value = displayValue(input, instanceState.settings.ai_model_next.value);
        return;
      }
      saveSettingsSection(section);
    });
  });
  document.getElementById('backup-run').addEventListener('click', runBackupNow);
}

// ── Backups (administrators) ──────────────────────────────────────────────

const RUN_STATUS = { ok: 'system.run_ok', failed: 'system.run_failed', running: 'system.run_running' };

function formatWhen(iso) {
  if (!iso) return '—';
  // In the schedule's time zone, not the browser's: "03:00" must read 03:00.
  const timeZone = instanceState?.settings.backup_timezone?.value;
  const options = { dateStyle: 'short', timeStyle: 'short' };
  try {
    return new Date(iso).toLocaleString(window.irisI18n.locale(), timeZone ? { ...options, timeZone } : options);
  } catch {
    return new Date(iso).toLocaleString(window.irisI18n.locale(), options);
  }
}

function renderBackupStatus(state) {
  document.getElementById('backup-destination').textContent =
    t('system.backup_destination', { path: state.destination })
    + ' · ' + (!state.enabled
      ? t('system.backup_auto_off')
      : state.catching_up
        ? t('system.backup_catching_up', { time: formatWhen(state.next_run).split(' ').pop() })
        : t('system.backup_next', { when: formatWhen(state.next_run) }));
  document.getElementById('backup-same-disk').hidden = !state.same_disk_as_data;

  const last = state.runs[0];
  const lastLine = document.getElementById('backup-last');
  lastLine.classList.toggle('danger-text', last?.status === 'failed');
  lastLine.textContent = state.running
    ? t('system.backup_running')
    : last
      ? `${t('system.backup_last', { when: formatWhen(last.finished_at || last.started_at) })} · ${label(RUN_STATUS, last.status)}`
        + (last.pruned ? ` · ${tn('system.backup_pruned', last.pruned)}` : '')
        + (last.message ? ` · ${last.message}` : '')
      : t('system.backup_none');
  document.getElementById('backup-run').disabled = state.running;

  document.getElementById('backup-list').innerHTML = state.snapshots.length
    ? `<table class="backup-table"><thead><tr><th>${t('system.dim_date')}</th><th>${t('system.col_version')}</th><th>${t('system.col_size')}</th><th>${t('system.col_retention')}</th></tr></thead><tbody>`
      + state.snapshots.map((item) => `<tr>
          <td>${escapeHtml(formatWhen(item.created_at))}</td>
          <td>${escapeHtml(item.iris_version || '?')} <small>${escapeHtml(item.iris_commit || '')}</small></td>
          <td>${escapeHtml(formatBytes(item.bytes_total))}</td>
          <td>${escapeHtml(item.retention_label)}</td>
        </tr>`).join('')
      + '</tbody></table>'
    : '';
  return state;
}

async function loadBackupStatus() {
  if (document.getElementById('backup-settings').hidden) return;
  if (!isSystemTabVisible()) return;
  try {
    const state = renderBackupStatus(await getBackupStatus());
    clearTimeout(backupPoll);
    if (state.running && isSystemTabVisible()) backupPoll = setTimeout(loadBackupStatus, 3000);
  } catch (error) {
    document.getElementById('backup-last').textContent = t('common.error', { message: error.message });
  }
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    clearTimeout(importPoll);
    clearTimeout(backupPoll);
    return;
  }
  if (!isSystemTabVisible()) return;
  if (['queued', 'running'].includes(previousImportStatus)) pollImportStatus();
  if (!document.getElementById('backup-settings')?.hidden) loadBackupStatus();
});

async function runBackupNow() {
  const button = document.getElementById('backup-run');
  button.disabled = true;
  try {
    await startBackup({ pin: document.getElementById('backup-pin').checked });
    document.getElementById('backup-pin').checked = false;
  } catch (error) {
    document.getElementById('backup-last').textContent = t('common.error', { message: error.message });
  }
  loadBackupStatus();
}
