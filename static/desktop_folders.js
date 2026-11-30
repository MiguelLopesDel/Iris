// "Pastas dos computadores": keep folders of a computer in Iris, as the phone's
// backup does. Made for people who never opened a terminal: connecting a
// computer is "download, open, wait", and folders are picked from big
// shortcuts (Imagens, Vídeos...) or by browsing the computer from here.
// iris-sync does the work on the computer; it checks in every few seconds and
// picks up what is chosen here (see core/desktop_agents.py).
import { escapeHtml, fetchInfo } from './api.js?v=59';
import { confirmModal, openModal, toast } from './ui.js?v=12';

const refreshTimers = new WeakMap();
let waitingForComputer = null; // ids known when an installer was downloaded

async function call(method, path, body) {
  const response = await fetch(path, {
    method,
    credentials: 'same-origin',
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401) { window.location.assign('/login'); throw new Error('Sessão expirada'); }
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
  if (minutes < 1) return 'agora há pouco';
  if (minutes < 60) return `há ${minutes} min`;
  return date.toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' });
}

// ── A connected computer ───────────────────────────────────────────────────

function statusBlock(agent) {
  const s = agent.status || {};
  if (!agent.online) {
    return `<p class="desktop-status off">Desligado. Quando ele ligar, continua sozinho de onde parou${agent.checked_in_at ? ` · visto ${escapeHtml(whenText(agent.checked_in_at))}` : ''}.</p>`;
  }
  if (s.state === 'syncing' && s.total) {
    const pct = Math.round((100 * s.done) / s.total);
    return `<p class="desktop-status">Enviando para o Iris: ${s.done} de ${s.total}</p>
      <div class="desktop-progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"><span style="width:${pct}%"></span></div>`;
  }
  if (s.error) return `<p class="desktop-status warn">Não conseguiu falar com o Iris agora; tenta de novo sozinho.</p>`;
  if (!agent.folders.length) return '<p class="desktop-status">Conectado. Escolha as pastas que devem ir para o Iris.</p>';
  return `<p class="desktop-status ok">✓ Tudo em dia${s.last_pass_at ? ` · conferido ${escapeHtml(whenText(s.last_pass_at))}` : ''}</p>`;
}

function foldersPart(agent) {
  const folders = agent.folders.map((folder) => `
    <li class="desktop-folder">
      <span class="desktop-folder-name" title="${escapeHtml(folder)}">📁 ${escapeHtml(folderName(folder))}
        <small>${escapeHtml(folder)}</small></span>
      <button class="btn btn-subtle" type="button" data-remove-folder="${escapeHtml(folder)}">Parar de enviar</button>
    </li>`).join('');
  const failures = agent.status?.failures || [];
  const failed = failures.length ? `
      <details class="settings-more">
        <summary>${failures.length} arquivo(s) não foram enviados</summary>
        <ul class="desktop-failures">${failures.map((f) => `<li><strong>${escapeHtml(folderName(f.path))}</strong> — ${escapeHtml(f.error)}</li>`).join('')}</ul>
      </details>` : '';
  return `
    <section class="desktop-part" data-agent="${escapeHtml(agent.device_id)}">
      <h6>📁 Pastas que vão para o Iris${agent.status?.version ? ` <small class="desktop-version">Iris Sync ${escapeHtml(agent.status.version)}</small>` : ''}</h6>
      ${statusBlock(agent)}
      ${folders ? `<ul class="desktop-folders">${folders}</ul>` : ''}
      <div class="desktop-actions">
        <button class="btn btn-primary" type="button" data-add-folder ${agent.online ? '' : 'disabled title="Ligue o computador para escolher pastas"'}>+ Escolher pasta</button>
        ${agent.folders.length ? `<button class="btn btn-subtle" type="button" data-sync-now ${agent.online ? '' : 'disabled'}>Conferir agora</button>` : ''}
      </div>
      ${failed}
    </section>`;
}

const AI_PAUSE_REASONS = {
  hours: 'Esperando o horário escolhido; volta sozinho.',
  computer: 'Pausado por você.',
  instance: 'Pausado pelo administrador do Iris.',
  consent_off: 'A análise por IA está desligada na sua conta (Configurações › Privacidade e IA).',
  not_accepted: 'O administrador não aceita processamento nos computadores das pessoas.',
};

function aiStatusText(ai) {
  const s = ai.status || {};
  if (!ai.online) return `Desligado${ai.checked_in_at ? ` · visto ${escapeHtml(whenText(ai.checked_in_at))}` : ''}.`;
  if (ai.paused) return 'Pausado por você.';
  if (s.state === 'working') return `Processando: ${s.done || 0} feita(s) agora · ${s.queue || 0} na fila`;
  if (s.state === 'paused') return escapeHtml(AI_PAUSE_REASONS[s.paused] || 'Pausado no servidor.');
  if (s.state === 'error') return 'Sem conexão com o Iris agora; tenta de novo sozinho.';
  if (s.state === 'starting') return 'Começando…';
  return '✓ Em dia: nenhuma foto esperando a IA.';
}

function aiPart(ai, hours) {
  const options = Object.entries(hours).map(([value, label]) =>
    `<option value="${escapeHtml(value)}" ${ai.hours === value ? 'selected' : ''}>${escapeHtml(label)}</option>`).join('');
  return `
    <section class="desktop-part" data-ai="${escapeHtml(ai.device_id)}">
      <h6>🧠 Processamento de IA${ai.status?.version ? ` <small class="desktop-version">worker ${escapeHtml(ai.status.version)}</small>` : ''}</h6>
      <p class="desktop-status">${aiStatusText(ai)}</p>
      <p class="system-hint">A IA lê as fotos neste computador (busca por significado, rostos, texto) no lugar do servidor.</p>
      <div class="desktop-actions">
        <button class="btn btn-subtle" type="button" data-ai-pause>${ai.paused ? '▶ Retomar' : '⏸ Pausar'}</button>
        <label class="desktop-ai-hours">Quando trabalhar
          <select data-ai-hours>${options}</select>
        </label>
      </div>
    </section>`;
}

function computerCard(computer, hours) {
  const sync = computer.sync
    ? foldersPart(computer.sync)
    : `<section class="desktop-part"><h6>📁 Pastas</h6>
        <p class="system-hint">Para enviar pastas deste computador ao Iris, conecte-o com o instalador (abaixo, em "Conectar outro computador").</p></section>`;
  const ai = computer.ai
    ? aiPart(computer.ai, hours)
    : `<details class="settings-more desktop-ai-offer">
        <summary>🧠 Este computador tem placa de vídeo?</summary>
        <p class="system-hint">Ele pode fazer a IA das suas fotos no lugar do servidor, que fica mais leve. A instalação
          ainda é para quem já usa Python com PyTorch.
          <a href="#" data-go-tab="system" data-go-target="my-ai-workers-box">Ver como</a></p>
      </details>`;
  return `
    <article class="desktop-agent">
      <div class="desktop-agent-head">
        <span class="desktop-agent-icon" aria-hidden="true">💻</span>
        <strong>${escapeHtml(computer.name)}</strong>
        <span class="desktop-online ${computer.online ? 'on' : ''}">${computer.online ? 'ligado' : 'desligado'}</span>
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
      ${first ? '<h5>Conecte seu computador</h5><p class="system-hint">Leva um minuto. Você não precisa digitar senha nem comandos.</p>' : ''}
      <ol class="desktop-steps">
        <li>
          <strong>Qual sistema o computador usa?</strong>
          <div class="desktop-os-choice">
            <button type="button" class="desktop-os ${os === 'windows' ? 'selected' : ''}" data-os="windows">🪟 Windows</button>
            <button type="button" class="desktop-os ${os === 'linux' ? 'selected' : ''}" data-os="linux">🐧 Linux</button>
          </div>
        </li>
        <li>
          <strong>Baixe o instalador <em>no computador que vai enviar as pastas</em></strong>
          <button type="button" class="btn btn-primary desktop-download" data-download>Baixar o instalador</button>
          <small class="system-hint">Ele já vem pronto para a sua conta, vale por 2 horas e serve para um computador.</small>
        </li>
        <li>
          <strong>Abra o arquivo baixado</strong>
          <div class="desktop-howto" data-howto="windows" ${os === 'windows' ? '' : 'hidden'}>
            <p>Dê dois cliques em <code>Instalar Iris no computador</code>. Se o Windows avisar
              <em>"O Windows protegeu o computador"</em>, clique em <strong>Mais informações</strong> e depois em
              <strong>Executar assim mesmo</strong>. Uma janela preta mostra o andamento; quando disser
              <strong>Pronto</strong>, pode fechá-la.</p>
          </div>
          <div class="desktop-howto" data-howto="linux" ${os === 'linux' ? '' : 'hidden'}>
            <p>Abra o Terminal e cole isto (depois aperte Enter):</p>
            <pre><code>sh ~/Downloads/instalar-iris.sh</code></pre>
            <button type="button" class="btn btn-subtle" data-copy="sh ~/Downloads/instalar-iris.sh">Copiar</button>
          </div>
        </li>
      </ol>
      <p class="desktop-waiting" hidden><span class="desktop-spinner" aria-hidden="true"></span>
        Esperando o computador aparecer aqui… Esta página continua sozinha quando ele conectar.</p>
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
  link.download = os === 'windows' ? 'Instalar Iris no computador.cmd' : 'instalar-iris.sh';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
}

// ── Choosing a folder ──────────────────────────────────────────────────────

// The folders people usually mean, in the languages a computer names them.
const COMMON = [
  { names: ['pictures', 'imagens', 'fotos', 'photos'], label: 'Imagens', icon: '🖼️' },
  { names: ['videos', 'vídeos'], label: 'Vídeos', icon: '🎬' },
  { names: ['music', 'músicas', 'musicas', 'música'], label: 'Músicas', icon: '🎵' },
  { names: ['desktop', 'área de trabalho', 'area de trabalho'], label: 'Área de Trabalho', icon: '🖥️' },
  { names: ['downloads', 'transferências'], label: 'Downloads', icon: '⬇️' },
  { names: ['documents', 'documentos'], label: 'Documentos', icon: '📄' },
];

// Asks the computer for a folder's subfolders and waits for its answer.
async function listOnComputer(agentId, path, seconds = 40) {
  const { request_id: requestId } = await call('POST', `${base(agentId)}/browse`, { path });
  for (let attempt = 0; attempt < seconds + 5; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, attempt < 10 ? 300 : 1000));
    const result = await call('GET', `${base(agentId)}/browse/${encodeURIComponent(requestId)}`);
    if (result.state === 'done') return result;
    if (result.state === 'superseded') throw new Error('Outra pasta foi aberta ao mesmo tempo. Tente de novo.');
  }
  throw new Error('O computador não respondeu. Ele está ligado?');
}

// Counts only what sits right in the folder, not in its subfolders: said plainly.
const mediaLabel = (count) => (count ? 'tem fotos, vídeos ou áudios' : '');

function pickFolder(agent) {
  return new Promise((resolve) => {
    const body = document.createElement('div');
    body.className = 'desktop-browser';
    let chosen = null;
    let finished = false;
    const finish = (value) => { if (!finished) { finished = true; resolve(value); } };
    const modal = openModal({
      kicker: agent.name,
      title: 'Qual pasta vai para o Iris?',
      body,
      actions: [
        { label: 'Cancelar', onClick: (close) => { close(); finish(null); } },
        { label: 'Enviar esta pasta', primary: true, onClick: (close) => { if (!chosen) return; close(); finish(chosen); } },
      ],
      onCancel: () => finish(null),
    });
    const confirm = modal.el.querySelector('.app-modal-actions .btn-primary');
    confirm.hidden = true;

    const loading = (text) => { body.innerHTML = `<p class="desktop-waiting"><span class="desktop-spinner" aria-hidden="true"></span>${text}</p>`; };

    // The computer's own folder window (Explorer, the GNOME/KDE picker), opened
    // there for the person sitting at it; Iris's browser stays as the fallback.
    async function nativeWindow() {
      loading(`Abrimos a janela de pastas no computador <strong>${escapeHtml(agent.name)}</strong>. `
        + 'Escolha a pasta lá e clique em OK; esta página continua sozinha.');
      try {
        const result = await listOnComputer(agent.device_id, '::pick::', 300);
        if (result.path) { modal.close(); finish(result.path); return; }
        await suggestions(result.error === 'unavailable'
          ? 'Não deu para abrir a janela nesse computador. Escolha por aqui:'
          : 'Nenhuma pasta escolhida.');
      } catch (err) {
        body.innerHTML = `<p class="system-warning">${escapeHtml(err.message)}</p>`;
      }
    }

    async function suggestions(note = '') {
      loading('Olhando as pastas do computador…');
      const home = agent.roots[0] || '';
      try {
        const listing = await listOnComputer(agent.device_id, home);
        const found = COMMON.map((kind) => ({
          ...kind,
          entry: listing.entries.find((e) => kind.names.includes(e.name.toLowerCase())),
        })).filter((kind) => kind.entry && !agent.folders.includes(kind.entry.path));
        chosen = null;
        confirm.hidden = true;
        const native = agent.status?.native_picker && !note.startsWith('Não deu');
        body.innerHTML = `
          ${note ? `<p class="system-hint">${escapeHtml(note)}</p>` : ''}
          ${native ? `
            <button type="button" class="desktop-native-pick" data-native>
              <span aria-hidden="true">🗂️</span>
              <strong>Escolher na janela de pastas do computador</strong>
              <small>Abre em ${escapeHtml(agent.name)}, como quando você salva um arquivo. Escolha lá e volte aqui.</small>
            </button>
            ${found.length ? '<p class="system-hint">Ou toque numa destas:</p>' : ''}` : (found.length ? '<p class="system-hint">Toque numa pasta para enviá-la ao Iris (com tudo o que tem dentro):</p>' : '')}
          <div class="desktop-suggestions">${found.map((kind) => `
            <button type="button" class="desktop-suggestion" data-pick="${escapeHtml(kind.entry.path)}">
              <span aria-hidden="true">${kind.icon}</span>
              <strong>${escapeHtml(kind.label)}</strong>
              <small>${escapeHtml(mediaLabel(kind.entry.media))}</small>
            </button>`).join('')}</div>
          <button type="button" class="btn btn-subtle" data-go="">📂 ${native ? 'Procurar por aqui' : 'Procurar outra pasta…'}</button>`;
      } catch (err) {
        body.innerHTML = `<p class="system-warning">${escapeHtml(err.message)}</p>`;
      }
    }

    async function show(path) {
      loading('Abrindo no computador…');
      try {
        const listing = await listOnComputer(agent.device_id, path);
        chosen = listing.path || null;
        confirm.hidden = !chosen;
        if (chosen) confirm.textContent = `Enviar "${folderName(chosen)}"`;
        const up = listing.path
          ? `<button class="btn btn-subtle" type="button" data-go="${escapeHtml(listing.parent ?? '')}">← Voltar</button>`
          : '<button class="btn btn-subtle" type="button" data-suggest>← Pastas comuns</button>';
        const rows = listing.entries.map((entry) => `
          <li><button class="desktop-browse-entry" type="button" data-go="${escapeHtml(entry.path)}">
            <span>📁 ${escapeHtml(entry.name)}</span><small>${entry.media ? escapeHtml(mediaLabel(entry.media)) : ''}</small>
          </button></li>`).join('');
        body.innerHTML = `
          <div class="desktop-browse-path">${up}<strong>${escapeHtml(listing.path ? folderName(listing.path) : 'Este computador')}</strong></div>
          ${listing.error ? `<p class="system-warning">${escapeHtml(listing.error)}</p>` : ''}
          <ul class="desktop-browse-list">${rows || '<li class="system-hint">Nenhuma pasta aqui dentro.</li>'}</ul>
          <p class="system-hint">${listing.path
            ? `Abra uma subpasta, ou envie <strong>${escapeHtml(folderName(listing.path))}</strong> inteira com o botão abaixo.`
            : 'Abra um lugar para ver as pastas dele.'}</p>`;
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
  if (agent.folders.includes(folder)) { toast('Essa pasta já vai para o Iris.', 'info'); return; }
  await call('PUT', `${base(agent.device_id)}/folders`, { folders: [...agent.folders, folder] });
  toast(`"${folderName(folder)}" vai para o Iris. O envio começa em instantes.`, 'success');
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
    box.textContent = 'Erro: ' + err.message;
    return;
  }
  const agents = computers.map((c) => c.sync).filter(Boolean);
  // A computer that just connected after an installer download: straight to its folders.
  if (waitingForComputer) {
    const fresh = agents.find((a) => !waitingForComputer.has(a.device_id) && a.online);
    if (fresh) {
      waitingForComputer = null;
      toast(`${fresh.name} conectado!`, 'success');
      setTimeout(() => addFolder(fresh, box).catch((err) => toast('Erro: ' + err.message, 'error')), 300);
    }
  }
  const openWizard = box.querySelector('.desktop-wizard:not([hidden])') && waitingForComputer;
  if (!openWizard) {
    box.innerHTML = computers.length
      ? computers.map((c) => computerCard(c, hours)).join('') + `<details class="settings-more"><summary>Conectar outro computador</summary>${wizard(false)}</details>`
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
      toast(select.value ? 'A IA deste computador só trabalha à noite (22h às 7h, no relógio dele).' : 'A IA deste computador trabalha a qualquer hora.', 'success');
    } catch (err) {
      toast('Erro: ' + err.message, 'error');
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
        navigator.clipboard?.writeText(copy.dataset.copy).then(() => toast('Copiado.', 'success'), () => {});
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
          toast('Erro: ' + err.message, 'error');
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
        toast(ai.paused ? 'A IA volta a trabalhar neste computador.' : 'Pausado: nenhuma foto nova vai para este computador.', 'success');
        await loadDesktopFolders(box);
      } catch (err) {
        toast('Erro: ' + err.message, 'error');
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
          `Fotos novas de "${folderName(folder)}" deixam de ir para o Iris. O que já foi enviado continua lá, `
          + 'e nada é apagado do computador.',
          { kicker: agent.name, title: 'Parar de enviar esta pasta?', confirmLabel: 'Parar' });
        if (!ok) return;
        await call('PUT', `${base(agent.device_id)}/folders`, { folders: agent.folders.filter((f) => f !== folder) });
        await loadDesktopFolders(box);
      } else if (event.target.closest('[data-sync-now]')) {
        await call('POST', `${base(agent.device_id)}/sync-now`);
        toast('O computador confere as pastas agora.', 'success');
      }
    } catch (err) {
      toast('Erro: ' + err.message, 'error');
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
    kicker: 'Computadores',
    title: 'Seus computadores no Iris',
    body: box,
    actions: [{ label: 'Fechar', onClick: (close) => { close(); loadDesktopFolders(); } }],
    onCancel: () => loadDesktopFolders(),
  });
  box.insertAdjacentHTML('beforebegin', '<p class="system-hint">O que cada computador faz pelo Iris: as pastas que ele envia sozinho, como o backup do celular, e, se tiver placa de vídeo, a IA das suas fotos.</p>');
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
      <strong>Do meu computador, sempre</strong>
      <small>Escolha pastas do computador. O que entrar nelas vai para o Iris sozinho, como o backup do celular.</small>
    </button>` : ''}
    <button type="button" class="add-media-choice" data-go-tab="system" data-go-target="import-section">
      <span aria-hidden="true">📤</span>
      <strong>Enviar fotos agora</strong>
      <small>Escolha alguns arquivos ou uma pasta para enviar uma vez.</small>
    </button>
    ${accounts ? `<button type="button" class="add-media-choice" data-go-tab="system" data-go-target="devices-panel">
      <span aria-hidden="true">📱</span>
      <strong>Do celular</strong>
      <small>Com o app Iris no Android, o backup das fotos é automático.</small>
    </button>` : ''}`;
  const modal = openModal({ kicker: 'Adicionar', title: 'De onde vêm as fotos?', body });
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
