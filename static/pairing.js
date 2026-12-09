// "Conectar um celular": the pairing code (QR + link) any signed-in person can show,
// and, for administrators, the addresses and certificate authority it offers.
import { escapeHtml } from './api.js?v=64';
import { openModal } from './ui.js?v=14';
const { t, tn } = window.irisI18n;

async function request(path, init = {}) {
  const response = await fetch(path, { credentials: 'same-origin', ...init });
  if (response.status === 401) { window.location.assign('/login'); throw new Error(t('common.session_expired')); }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
  return body;
}

export function fetchPairing() {
  return request(`/api/pairing?current=${encodeURIComponent(window.location.origin)}`);
}

function groupedFingerprint(hex) {
  return hex.toUpperCase().match(/.{2}/g).join(':');
}

export async function showPairing() {
  let code;
  try {
    code = await fetchPairing();
  } catch (error) {
    openModal({ kicker: t('pairing.kicker'), title: t('pairing.title'), body: `<p>${escapeHtml(t('common.error', { message: error.message }))}</p>` });
    return;
  }
  if (!code.addresses.length) {
    openModal({
      kicker: t('pairing.kicker'),
      title: t('pairing.title'),
      body: `<p>${t('pairing.no_address')}</p>`,
    });
    return;
  }
  const body = document.createElement('div');
  body.className = 'pairing-body';
  body.innerHTML = `
    <div class="pairing-qr" role="img" aria-label="${t('pairing.qr_label')}">${code.qr_svg}</div>
    <ol class="pairing-steps">
      <li>${t('pairing.step1_html')}</li>
      <li>${t('pairing.step2_html')}</li>
    </ol>
    ${code.identity_code ? `<p class="pairing-identity">${t('pairing.server_code')}
      <strong>${escapeHtml(code.identity_code)}</strong>
      <span class="system-hint">${t('pairing.other_code')}</span></p>` : ''}
    <p class="system-hint">${t('pairing.addresses')}</p>
    <ul class="pairing-addresses">${code.addresses.map((a) => `<li><code>${escapeHtml(a)}</code></li>`).join('')}</ul>
    ${code.ca_sha256 ? `<p class="system-hint">${t('pairing.ca')}<br><code class="pairing-fingerprint">${escapeHtml(groupedFingerprint(code.ca_sha256))}</code></p>` : ''}
    <label class="pairing-link">${t('pairing.copy_as_text')}
      <input type="text" readonly>
    </label>
    <p class="system-hint">${t('pairing.code_is_safe')}</p>`;
  const linkInput = body.querySelector('.pairing-link input');
  linkInput.value = code.uri;
  linkInput.addEventListener('focus', () => linkInput.select());
  openModal({
    kicker: t('pairing.kicker'),
    title: t('pairing.title'),
    body,
    actions: [{
      label: t('pairing.copy'),
      onClick: async () => {
        try { await navigator.clipboard.writeText(code.uri); } catch (_) { linkInput.select(); }
      },
    }],
  });
}

/** Anyone's card: the local authority a computer trusts to open this server over HTTPS. */
export async function loadComputerTrust() {
  const card = document.getElementById('computer-trust');
  if (!card) return;
  let authority;
  try {
    // 404 when the server has no certificate of its own (IRIS_TLS off or custom).
    authority = await request('/api/tls/local-ca');
  } catch (_) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  document.getElementById('computer-trust-download').href = authority.download;
  document.getElementById('computer-trust-status').innerHTML = t('pairing.trust_check_html', {
      code: escapeHtml(authority.identity_code),
      sha: `<code class="pairing-fingerprint">${escapeHtml(groupedFingerprint(authority.sha256))}</code>`,
      names: authority.names.map((name) => `<code>${escapeHtml(name)}</code>`).join(', '),
    });
  const warning = document.getElementById('computer-trust-address');
  const host = window.location.hostname.replace(/^\[|\]$/g, '').toLowerCase();
  const covered = authority.names.some((name) => name.toLowerCase() === host);
  warning.hidden = covered;
  if (!covered) {
    // Trusting the authority would not help here: browsers check the name too.
    warning.innerHTML = t('pairing.host_warning_html', { host: `<code>${escapeHtml(host)}</code>` });
  }
}

/** Administrator card: the authority the pairing code points to. */
export async function loadPairingAuthority() {
  const status = document.getElementById('pairing-ca-status');
  const remove = document.getElementById('pairing-ca-remove');
  if (!status) return;
  try {
    const code = await fetchPairing();
    status.innerHTML = code.ca_sha256
      ? t('pairing.ca_set_html', { sha: `<code class="pairing-fingerprint">${escapeHtml(groupedFingerprint(code.ca_sha256))}</code>` })
      : t('pairing.ca_none');
    remove.hidden = !code.ca_sha256;
  } catch (error) {
    status.textContent = t('common.error', { message: error.message });
  }
}

export function bindPairingAuthority() {
  const input = document.getElementById('pairing-ca-file');
  const remove = document.getElementById('pairing-ca-remove');
  const status = document.getElementById('pairing-ca-status');
  input.addEventListener('change', async () => {
    const file = input.files[0];
    input.value = '';
    if (!file) return;
    if (file.size > 65536) { status.textContent = t('pairing.file_too_big'); return; }
    try {
      await request('/api/admin/pairing/ca', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pem: await file.text() }),
      });
      await loadPairingAuthority();
    } catch (error) {
      status.textContent = t('common.error', { message: error.message });
    }
  });
  remove.addEventListener('click', async () => {
    try {
      await request('/api/admin/pairing/ca', { method: 'DELETE' });
      await loadPairingAuthority();
    } catch (error) {
      status.textContent = t('common.error', { message: error.message });
    }
  });
}
