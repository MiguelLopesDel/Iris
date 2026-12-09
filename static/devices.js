// "Dispositivos conectados": every phone and browser signed in to this account.
// Disconnecting one invalidates its session; disconnecting this browser signs out.
import { escapeHtml } from './api.js?v=66';
import { confirmModal } from './ui.js?v=14';
const { t, tn } = window.irisI18n;

const PLATFORM_LABELS = { web: 'devices.platform_web', android: 'devices.platform_android', desktop: 'devices.platform_desktop' };

function lastSeen(iso) {
  if (!iso) return '';
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? '' : t('devices.seen', { when: date.toLocaleString(window.irisI18n.locale(), { dateStyle: 'short', timeStyle: 'short' }) });
}

// Unused this long, a sign-in is most likely an old phone or browser.
const STALE_DAYS = 30;

function isStale(device, now = Date.now()) {
  if (device.current || !device.last_seen_at) return false;
  const seen = new Date(device.last_seen_at).getTime();
  return !Number.isNaN(seen) && now - seen > STALE_DAYS * 86400000;
}

function deviceRow(device) {
  return `
    <li class="device-row" data-device="${escapeHtml(device.id)}">
      <span class="device-name">${escapeHtml(device.name)}${device.current ? ` <span class="device-current">${t('devices.this_browser')}</span>` : ''}</span>
      <span class="device-meta">${escapeHtml(PLATFORM_LABELS[device.platform] ? t(PLATFORM_LABELS[device.platform]) : device.platform || '')}${device.last_seen_at ? ' · ' + escapeHtml(lastSeen(device.last_seen_at)) : ''}</span>
      <button class="btn btn-subtle" type="button" data-revoke>${t(device.current ? 'devices.sign_out' : 'devices.disconnect')}</button>
    </li>`;
}

export async function loadDevices() {
  const list = document.getElementById('devices-list');
  if (!list) return;
  const response = await fetch('/api/sync/devices', { credentials: 'same-origin' });
  if (response.status === 401) { window.location.assign('/login'); return; }
  if (!response.ok) { list.textContent = t('common.error', { message: `HTTP ${response.status}` }); return; }
  const { devices } = await response.json();
  devices.sort((a, b) => (b.current - a.current) || String(b.last_seen_at).localeCompare(String(a.last_seen_at)));
  const recent = devices.filter((device) => !isStale(device));
  const stale = devices.filter((device) => isStale(device));
  // Old sign-ins pile up (every reinstall and every browser adds one): keep
  // them out of the way, and let them all go at once.
  const staleBlock = stale.length ? `
    <li class="device-stale">
      <details>
        <summary>${tn('devices.stale', stale.length, { days: STALE_DAYS })}</summary>
        <ul class="devices-list">${stale.map(deviceRow).join('')}</ul>
        <button class="btn btn-subtle btn-danger" type="button" data-revoke-stale>${t('devices.disconnect_these')}</button>
      </details>
    </li>` : '';
  list.innerHTML = (recent.map(deviceRow).join('') + staleBlock) || `<li class="device-row">${t('devices.none')}</li>`;
  list.querySelectorAll('[data-revoke]').forEach((button) => {
    const row = button.closest('[data-device]');
    const device = devices.find((item) => item.id === row.dataset.device);
    button.addEventListener('click', () => revoke(device));
  });
  list.querySelector('[data-revoke-stale]')?.addEventListener('click', () => revokeStale(stale));
}

async function revokeStale(stale) {
  const confirmed = await confirmModal(
    tn('devices.stale_confirm', stale.length),
    { title: t('devices.stale_confirm_title'), confirmLabel: t('devices.disconnect_all'), danger: true },
  );
  if (!confirmed) return;
  for (const device of stale) {
    await fetch(`/api/sync/devices/${encodeURIComponent(device.id)}`, { method: 'DELETE', credentials: 'same-origin' });
  }
  await loadDevices();
}

async function revoke(device) {
  const confirmed = await confirmModal(
    device.current
      ? t('devices.sign_out_confirm')
      : t('devices.disconnect_confirm', { name: device.name }),
    { title: t(device.current ? 'devices.sign_out_title' : 'devices.disconnect_title'), confirmLabel: t(device.current ? 'devices.sign_out' : 'devices.disconnect'), danger: true },
  );
  if (!confirmed) return;
  const response = await fetch(`/api/sync/devices/${encodeURIComponent(device.id)}`, { method: 'DELETE', credentials: 'same-origin' });
  if (device.current || response.status === 401) { window.location.assign('/login'); return; }
  await loadDevices();
}
