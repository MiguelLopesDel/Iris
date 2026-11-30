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
} from './api.js?v=59';
import { confirmModal } from './ui.js?v=12';
import { loadDevices } from './devices.js?v=9';
import { bindDesktopFolders, loadDesktopFolders } from './desktop_folders.js?v=10';
import { bindPairingAuthority, loadComputerTrust, loadPairingAuthority, showPairing } from './pairing.js?v=11';
import { uploadFiles } from './web_upload.js?v=1';
import { loadAdminAi, loadMyAi, syncAiModeCards, syncSettingsNav } from './settings_ai.js?v=7';
import { loadUpdates } from './updates.js?v=7';

let initialized = false;
let importPoll = null;
let previousImportStatus = null;
let systemInfo = null;
let accountUpload = null;

export function initSystem() {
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
    privateHealth.innerHTML = `<strong>${info.total_records}</strong> itens na sua biblioteca`
      + (info.capabilities?.semantic_search ? '' : ' · busca por IA indisponível neste servidor');
    if (hostAdministration) {
      health.innerHTML = `<strong>${info.total_records}</strong> itens indexados`
        + (info.missing_count ? ` · <span class="danger-text">${info.missing_count} ausentes</span>` : ' · arquivos disponíveis');
    }
    return info;
  } catch (error) {
    health.textContent = `Erro: ${error.message}`;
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
    status.textContent = `Conta de ${result.user.display_name || result.user.username} criada.`;
    document.getElementById('account-password').value = '';
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  } finally {
    button.disabled = false;
  }
}

async function saveSettings() {
  const button = document.getElementById('system-save');
  const health = document.getElementById('system-health');
  button.disabled = true;
  health.textContent = 'Recarregando banco e modelo...';
  try {
    const result = await updateSettings({
      db_path: document.getElementById('system-db').value,
      media_root: document.getElementById('system-media-root').value,
      model_name: document.getElementById('system-model').value,
    });
    health.textContent = `${result.total_records} itens carregados.`;
    window.location.reload();
  } catch (error) {
    health.textContent = `Erro: ${error.message}`;
  } finally {
    button.disabled = false;
  }
}

async function browseFolder(path) {
  const list = document.getElementById('folder-list');
  list.innerHTML = '<span class="filter-empty">Carregando pastas...</span>';
  try {
    const data = await browseFilesystem(path || '');
    document.getElementById('import-folder').value = data.path;
    list.innerHTML = data.directories.length
      ? data.directories.map(directory =>
          `<button class="folder-entry" type="button" data-path="${escapeHtml(directory.path)}">${escapeHtml(directory.name)}</button>`
        ).join('')
      : '<span class="filter-empty">Sem subpastas.</span>';
    list.querySelectorAll('.folder-entry').forEach(button => {
      button.addEventListener('click', () => browseFolder(button.dataset.path));
    });
  } catch (error) {
    list.textContent = `Erro: ${error.message}`;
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
  status.textContent = 'Enviando importação...';
  try {
    await startImport(form);
    pollImportStatus(true);
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
    button.disabled = false;
  }
}

async function pollImportStatus(immediate = false) {
  if (importPoll) clearTimeout(importPoll);
  if (accountUpload) return; // the upload owns the status line while it runs
  if (!document.getElementById('import-status')) return;
  try {
    const job = await getImportStatus();
    const status = document.getElementById('import-status');
    const button = document.getElementById('import-start');
    const progress = job.total ? ` ${Math.min(job.done + 1, job.total)}/${job.total}` : '';
    const reviewHint = (['completed', 'interrupted'].includes(job.status) && job.quarantined)
      ? ' — veja “Revisão de importação” abaixo.'
      : '';
    status.textContent = job.status === 'idle'
      ? 'Nenhuma importação em andamento.'
      : `${job.message || job.status}${progress}${job.current ? ` · ${job.current}` : ''}${reviewHint}`;
    button.disabled = ['queued', 'running'].includes(job.status);
    // Don't reload on "import anyway" jobs from the review panel — that would
    // interrupt the user clicking through items. Only the main import reloads.
    if (['queued', 'running'].includes(previousImportStatus) && job.status === 'completed' && !job.forced) {
      handleImportComplete(job);
    }
    previousImportStatus = job.status;
    if (['queued', 'running'].includes(job.status)) {
      importPoll = setTimeout(pollImportStatus, immediate ? 250 : 1200);
    }
  } catch (error) {
    document.getElementById('import-status').textContent = `Erro: ${error.message}`;
  }
}

const number = new Intl.NumberFormat('pt-BR');

function formatSize(bytes) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return `${value.toLocaleString('pt-BR', { maximumFractionDigits: unit > 1 ? 1 : 0 })} ${units[unit]}`;
}

function warnBeforeLeaving(event) {
  event.preventDefault();
  event.returnValue = '';
}

function renderUploadProgress(stats) {
  const parts = [];
  if (stats.done < stats.total && stats.sentBytes === 0 && stats.hashedBytes < stats.totalBytes) {
    parts.push(`Lendo arquivos… ${formatSize(stats.hashedBytes)} de ${formatSize(stats.totalBytes)}`);
  } else {
    parts.push(`${number.format(stats.done)} de ${number.format(stats.total)} arquivos`);
  }
  if (stats.bytesPerSecond > 0 && stats.done < stats.total) parts.push(`${formatSize(stats.bytesPerSecond)}/s`);
  if (stats.duplicates) parts.push(`${number.format(stats.duplicates)} já estavam na biblioteca`);
  if (stats.resumedBytes) parts.push(`${formatSize(stats.resumedBytes)} retomados`);
  if (stats.failed.length) parts.push(`${number.format(stats.failed.length)} com falha`);
  document.getElementById('import-status').textContent = parts.join(' · ');

  const failures = document.getElementById('import-failures');
  failures.hidden = !stats.failed.length;
  if (stats.failed.length) {
    failures.querySelector('summary').textContent = `Ver ${number.format(stats.failed.length)} arquivo(s) com falha`;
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
  const transfer = new DataTransfer();
  for (const file of files) transfer.items.add(file);
  document.getElementById('import-files').files = transfer.files;
  document.getElementById('import-folder-files').value = '';
  runAccountUpload();
  return true;
}

async function runAccountUpload() {
  const status = document.getElementById('import-status');
  const button = document.getElementById('import-start');
  const stopButton = document.getElementById('import-stop');
  const files = [
    ...document.getElementById('import-files').files,
    ...document.getElementById('import-folder-files').files,
  ];
  if (!files.length) {
    status.textContent = 'Escolha arquivos ou uma pasta para enviar.';
    return;
  }
  accountUpload = new AbortController();
  button.disabled = true;
  stopButton.hidden = false;
  window.addEventListener('beforeunload', warnBeforeLeaving);
  try {
    const result = await uploadFiles(files, { onProgress: renderUploadProgress, signal: accountUpload.signal });
    renderUploadProgress(result);
    const summary = `Enviados ${number.format(result.sent)}`
      + (result.duplicates ? ` · ${number.format(result.duplicates)} já estavam na biblioteca` : '')
      + (result.resumedBytes ? ` · ${formatSize(result.resumedBytes)} retomados` : '')
      + (result.failed.length ? ` · ${number.format(result.failed.length)} com falha` : '');
    status.textContent = result.stoppedReason
      ? `${result.stoppedReason} ${summary}. Escolha os mesmos arquivos para continuar de onde parou.`
      : `Concluído. ${summary}.`;
    if (result.sent) {
      const reload = document.createElement('button');
      reload.className = 'btn btn-subtle';
      reload.type = 'button';
      reload.textContent = 'Atualizar galeria';
      reload.addEventListener('click', () => window.location.reload());
      status.append(' ', reload);
    }
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  } finally {
    window.removeEventListener('beforeunload', warnBeforeLeaving);
    accountUpload = null;
    button.disabled = false;
    stopButton.hidden = true;
  }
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
  date: 'Data', source_app: 'App', location: 'Local', device: 'Dispositivo',
};

function showSuggestionModal(suggestions) {
  const overlay = document.createElement('div');
  overlay.className = 'suggest-modal';
  overlay.innerHTML = `
    <div class="suggest-card">
      <header>
        <h3>Organizar em álbuns?</h3>
        <p>Detectamos grupos pelos metadados das mídias importadas. Escolha e edite os nomes.</p>
      </header>
      <div class="suggest-list"></div>
      <footer>
        <span class="suggest-status"></span>
        <div class="suggest-actions">
          <button class="btn btn-subtle" data-act="skip">Agora não</button>
          <button class="btn btn-primary" data-act="create">Criar selecionadas</button>
        </div>
      </footer>
    </div>`;

  const list = overlay.querySelector('.suggest-list');
  suggestions.forEach((sug, i) => {
    const row = document.createElement('label');
    row.className = 'suggest-row';
    row.innerHTML = `
      <input type="checkbox" class="suggest-check" data-i="${i}" checked>
      <span class="suggest-badge">${DIMENSION_LABELS[sug.dimension] || sug.dimension}</span>
      <input type="text" class="suggest-name" data-i="${i}" value="${escapeHtml(sug.name)}">
      <span class="suggest-count">${sug.count} itens</span>`;
    list.appendChild(row);
  });

  const close = () => { overlay.remove(); window.location.reload(); };
  overlay.querySelector('[data-act="skip"]').addEventListener('click', close);
  overlay.querySelector('[data-act="create"]').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    const statusEl = overlay.querySelector('.suggest-status');
    let created = 0;
    for (let i = 0; i < suggestions.length; i++) {
      const check = overlay.querySelector(`.suggest-check[data-i="${i}"]`);
      if (!check.checked) continue;
      const name = overlay.querySelector(`.suggest-name[data-i="${i}"]`).value.trim();
      if (!name) continue;
      statusEl.textContent = `Criando “${name}”…`;
      try {
        await createCollectionFromSuggestion(name, suggestions[i].db_ids);
        created += 1;
      } catch (err) {
        statusEl.textContent = `Erro em “${name}”: ${err.message}`;
      }
    }
    statusEl.textContent = `${created} álbum(ns) criado(s). Atualizando…`;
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
      status.textContent = 'Destino não configurado — configure um caminho externo para ativar os snapshots.';
    } else if (!cfg.dir_ok) {
      status.textContent = `⚠ ${cfg.error || 'Destino indisponível.'}`;
    } else {
      status.textContent = (cfg.warnings && cfg.warnings.length) ? `⚠ ${cfg.warnings[0]}` : 'Destino pronto. ✓';
    }
  } catch (error) {
    document.getElementById('backup-config-status').textContent = `Erro: ${error.message}`;
  }
  await loadSnapshots();
}

async function saveBackupSettings() {
  const status = document.getElementById('backup-config-status');
  status.textContent = 'Salvando...';
  try {
    const res = await saveBackupConfig({
      backupDir: document.getElementById('backup-dir').value.trim(),
      backupAuto: document.getElementById('backup-auto').checked,
      keepLast: Number(document.getElementById('backup-keep').value) || 10,
    });
    status.textContent = (res.warnings && res.warnings.length) ? `Salvo. ⚠ ${res.warnings[0]}` : 'Salvo. ✓';
    await loadSnapshots();
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  }
}

async function loadSnapshots() {
  const list = document.getElementById('snapshot-list');
  try {
    const data = await listSnapshots();
    if (!data.configured) {
      list.innerHTML = '<span class="filter-empty">Configure um destino para ver o histórico.</span>';
      return;
    }
    if (!data.snapshots.length) {
      list.innerHTML = '<span class="filter-empty">Nenhum snapshot ainda.</span>';
      return;
    }
    list.innerHTML = data.snapshots.map(snapshotRow).join('');
    list.querySelectorAll('[data-restore]').forEach(btn => {
      btn.addEventListener('click', () => runRestoreSnapshot(btn.dataset.restore, btn.dataset.mode));
    });
  } catch (error) {
    list.innerHTML = `<span class="filter-empty">Erro: ${escapeHtml(error.message)}</span>`;
  }
}

function snapshotRow(s) {
  const when = (s.created_at || '').replace('T', ' ').replace(/(\+.*|Z)$/, '');
  const reason = s.reason ? ` · ${escapeHtml(s.reason)}` : '';
  const count = (s.meme_count != null) ? ` · ${s.meme_count} memes` : '';
  const corrupt = s.corrupt ? ' · ⚠ corrompido' : '';
  return `
    <div class="snapshot-row">
      <div class="snapshot-meta">
        <strong>${escapeHtml(when || s.id)}</strong>
        <span>${escapeHtml(formatBytes(s.size_bytes))}${reason}${count}${corrupt}</span>
      </div>
      <div class="snapshot-actions">
        <button class="btn btn-subtle" data-restore="${escapeHtml(s.id)}" data-mode="overlay">Restaurar</button>
        <button class="btn btn-danger" data-restore="${escapeHtml(s.id)}" data-mode="mirror">Restaurar (espelho)</button>
      </div>
    </div>`;
}

async function runSnapshot() {
  const status = document.getElementById('snapshot-status');
  status.textContent = 'Criando snapshot...';
  try {
    const res = await createSnapshot('manual');
    status.textContent = `Snapshot criado (${formatBytes(res.snapshot.size_bytes)}). ✓`;
    await loadSnapshots();
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  }
}

async function runRestoreSnapshot(id, mode) {
  const label = mode === 'mirror'
    ? 'Restaurar em modo ESPELHO apaga bancos/índices órfãos. Continuar?'
    : 'Restaurar este snapshot por cima do estado atual? (um snapshot de segurança será criado antes)';
  const ok = await confirmModal(label, { kicker: 'Sistema', title: 'Confirmar operação?', confirmLabel: 'Continuar', danger: true });
  if (!ok) return;
  const status = document.getElementById('snapshot-status');
  status.textContent = 'Restaurando...';
  try {
    await restoreSnapshot(id, mode);
    status.textContent = 'Restaurado. Recarregando...';
    setTimeout(() => window.location.reload(), 800);
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  }
}

async function runReconcile() {
  const status = document.getElementById('media-status');
  status.textContent = 'Reconciliando mídia...';
  try {
    const res = await reconcileMedia();
    status.textContent = `Mídia: ${res.present}/${res.total} presentes · ${res.relinked.length} relinkadas · ${res.missing.length} faltando.`;
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  }
}

async function runExport() {
  const status = document.getElementById('media-status');
  const okExport = await confirmModal('Exportar a biblioteca inteira para o disco externo? Pode ser grande e demorado.', { kicker: 'Sistema', title: 'Exportar biblioteca?', confirmLabel: 'Exportar' });
  if (!okExport) return;
  status.textContent = 'Exportando biblioteca (streaming)...';
  try {
    const res = await exportMedia();
    status.textContent = `Exportado: ${res.files} arquivos (${formatBytes(res.bytes)}) → ${res.path}`;
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  }
}

// ── Instance settings (administrators) ────────────────────────────────────
// Every field declares the setting it edits (data-setting) and, optionally, a
// display scale (data-scale, e.g. bytes shown as GiB). Saving a section sends
// only the fields that changed, so untouched ones keep following .env.

const SOURCE_LABELS = { interface: 'definido aqui', env: 'do arquivo .env', default: 'padrão' };
const STRATEGY_LABELS = { reflink: 'reflink', hardlink: 'hard link', copy: 'cópia comum', auto: 'automático' };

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
  cpu_image: 'Esta instalação usa a imagem sem suporte a CUDA. Para usar uma GPU NVIDIA, rode '
    + './scripts/server.sh install numa máquina com o driver NVIDIA e o NVIDIA Container Toolkit: '
    + 'o instalador detecta a GPU e escolhe a imagem certa.',
  not_visible: 'A imagem tem suporte a CUDA, mas nenhuma GPU chegou ao container. Confira o driver NVIDIA '
    + 'e o NVIDIA Container Toolkit e rode ./scripts/server.sh install de novo.',
};

function renderGpuStatus(gpu) {
  const report = document.getElementById('instance-gpu-report');
  if (!report || !gpu) return;
  report.textContent = gpu.available
    ? `GPU detectada: ${gpu.name || 'NVIDIA'} · ${gpu.in_use ? 'em uso agora' : 'não está sendo usada'}`
    : (GPU_REASONS[gpu.reason] || 'Nenhuma GPU NVIDIA disponível nesta instalação.');
}

function renderInstanceSettings(state) {
  instanceState = state;
  const { settings, storage } = state;
  renderGpuStatus(state.gpu);
  const yes = (flag) => (flag ? 'sim' : 'não');
  document.getElementById('instance-storage-report').textContent =
    `Disco dos dados: ${storage.filesystem} · reflink: ${yes(storage.reflink)}`
    + ` · hard link: ${yes(storage.hardlink)} · em uso agora: ${STRATEGY_LABELS[storage.strategy] || storage.strategy}`;
  const warning = document.getElementById('instance-storage-warning');
  warning.hidden = !storage.warning;
  warning.textContent = storage.warning
    ? `A opção salva não funciona neste disco e o modo automático foi usado: ${storage.warning}`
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
    const fallback = setting.env_value !== null ? 'Usar valor do .env' : 'Usar padrão';
    element.innerHTML = escapeHtml(SOURCE_LABELS[setting.source] || setting.source)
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
      status.textContent = `Erro: ${error.message}`;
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
      if (value === '' || Number.isNaN(Number(value))) throw new Error('Preencha os campos numéricos.');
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
    status.textContent = 'Nada mudou.';
    return;
  }
  button.disabled = true;
  status.textContent = 'Salvando...';
  try {
    renderInstanceSettings(await saveInstanceSettings(changed));
    status.textContent = 'Configurações salvas. Valem a partir de agora, sem reiniciar.';
    loadBackupStatus();
    if (section.id === 'ai-settings') loadAdminAi();
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  } finally {
    button.disabled = false;
  }
}

async function resetSetting(section, key) {
  const status = section.querySelector('[data-settings-status]');
  try {
    renderInstanceSettings(await resetInstanceSetting(key));
    status.textContent = 'Voltou ao valor do instalador.';
    loadBackupStatus();
  } catch (error) {
    status.textContent = `Erro: ${error.message}`;
  }
}

function bindSettingsSections() {
  document.querySelectorAll('[data-settings-section]').forEach((section) => {
    section.addEventListener('click', (event) => {
      if (event.target.closest('[data-save-settings]')) saveSettingsSection(section);
      const key = event.target.closest('[data-reset-setting]')?.dataset.resetSetting;
      if (key) resetSetting(section, key);
    });
  });
  document.getElementById('backup-run').addEventListener('click', runBackupNow);
}

// ── Backups (administrators) ──────────────────────────────────────────────

const RUN_STATUS = { ok: 'concluído', failed: 'falhou', running: 'em andamento' };

function formatWhen(iso) {
  if (!iso) return '—';
  // In the schedule's time zone, not the browser's: "03:00" must read 03:00.
  const timeZone = instanceState?.settings.backup_timezone?.value;
  const options = { dateStyle: 'short', timeStyle: 'short' };
  try {
    return new Date(iso).toLocaleString('pt-BR', timeZone ? { ...options, timeZone } : options);
  } catch {
    return new Date(iso).toLocaleString('pt-BR', options);
  }
}

function renderBackupStatus(state) {
  document.getElementById('backup-destination').textContent =
    `Destino: ${state.destination}`
    + (!state.enabled
      ? ' · backup automático desligado'
      : state.catching_up
        ? ` · o backup das ${formatWhen(state.next_run).split(' ').pop()} de hoje ainda não rodou: roda nos próximos minutos`
        : ` · próximo backup: ${formatWhen(state.next_run)}`);
  document.getElementById('backup-same-disk').hidden = !state.same_disk_as_data;

  const last = state.runs[0];
  const lastLine = document.getElementById('backup-last');
  lastLine.classList.toggle('danger-text', last?.status === 'failed');
  lastLine.textContent = state.running
    ? 'Backup em andamento...'
    : last
      ? `Último: ${formatWhen(last.finished_at || last.started_at)} · ${RUN_STATUS[last.status] || last.status}`
        + (last.pruned ? ` · ${last.pruned} antigo(s) apagado(s) pela política` : '')
        + (last.message ? ` · ${last.message}` : '')
      : 'Nenhum backup feito ainda.';
  document.getElementById('backup-run').disabled = state.running;

  document.getElementById('backup-list').innerHTML = state.snapshots.length
    ? `<table class="backup-table"><thead><tr><th>Data</th><th>Versão do Iris</th><th>Tamanho</th><th>Retenção</th></tr></thead><tbody>`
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
  try {
    const state = renderBackupStatus(await getBackupStatus());
    clearTimeout(backupPoll);
    if (state.running) backupPoll = setTimeout(loadBackupStatus, 3000);
  } catch (error) {
    document.getElementById('backup-last').textContent = `Erro: ${error.message}`;
  }
}

async function runBackupNow() {
  const button = document.getElementById('backup-run');
  button.disabled = true;
  try {
    await startBackup({ pin: document.getElementById('backup-pin').checked });
    document.getElementById('backup-pin').checked = false;
  } catch (error) {
    document.getElementById('backup-last').textContent = `Erro: ${error.message}`;
  }
  loadBackupStatus();
}
