/* The model-comparison page: one query, ranked by the current and the next
   search model over the items the next one already processed. */
(() => {
  const { t, tn } = irisI18n;
  const form = document.querySelector('#preview-form');
  const status = document.querySelector('#preview-status');
  const columns = document.querySelector('#preview-columns');

  const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function column(title, hits) {
    const cards = hits.map((hit) => `
      <figure>
        ${hit.thumbnail_url ? `<img src="${escapeHtml(hit.thumbnail_url)}" alt="" loading="lazy">` : '<span class="ai-preview-empty-thumb"></span>'}
        <figcaption><b>${escapeHtml(hit.name)}</b> · ${hit.score.toFixed(3)}${hit.text ? `<br><small>${escapeHtml(hit.text)}</small>` : ''}</figcaption>
      </figure>`).join('');
    return `<section><h2>${escapeHtml(title)}</h2>
      <div class="ai-preview-grid">${cards || `<p class="system-hint">${escapeHtml(t('preview.nothing'))}</p>`}</div></section>`;
  }

  async function load(query) {
    status.textContent = query ? t('common.loading') : '';
    const url = new URL('/api/ai/preview', window.location.origin);
    if (query) url.searchParams.set('q', query);
    const response = await fetch(url, { credentials: 'same-origin' });
    if (response.status === 401) { window.location.assign('/login'); return; }
    if (!response.ok) { status.textContent = t('common.error', { message: `HTTP ${response.status}` }); return; }
    const data = await response.json();
    if (!data.migrating) {
      form.hidden = true;
      status.textContent = t('preview.not_migrating');
      columns.innerHTML = '';
      return;
    }
    if (!query) {
      status.textContent = t('preview.models', { current: data.current_model, target: data.target });
      return;
    }
    status.textContent = `${tn('preview.processed', data.processed)} · ${tn('preview.with_current', data.with_current)}`;
    columns.innerHTML = column(t('preview.new_model', { name: data.target }), data.new)
      + column(t('preview.current_model', { name: data.current_model }), data.current);
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    load(new FormData(form).get('q').trim()).catch((error) => {
      status.textContent = t('common.error', { message: error.message });
    });
  });
  load('');
})();
