/* ── Iris Duplicates module ───────────────────────────────────────────────── */

import { escapeHtml, fetchDuplicates, mediaUrl } from './api.js?v=62';
const { t, tn } = window.irisI18n;

var viewMode = 'groups'; // 'groups' | 'flat'
var lastGroups = null;
var dupToken = 0;
var dupController = null;
var duplicateLevels = {
  exact: { threshold: 0.995, help: 'duplicates.mode_exact' },
  close: { threshold: 0.985, help: 'duplicates.mode_close' },
  explore: { threshold: 0.94, help: 'duplicates.mode_explore' },
};

export function initDuplicates() {
  var level = document.getElementById('dup-level');
  level.onchange = function() {
    var preset = duplicateLevels[this.value] || duplicateLevels.close;
    document.getElementById('dup-threshold').value = preset.threshold;
    document.getElementById('dup-level-help').textContent = t(preset.help);
  };
  document.getElementById('btn-find-duplicates').onclick = loadDuplicates;
  document.getElementById('dup-view-mode').onchange = function() {
    viewMode = this.value;
    if (lastGroups) renderDuplicateResults(lastGroups);
    else loadDuplicates();
  };

  // Delegate: copy-path buttons use data attributes (safe from onclick escaping bugs)
  document.getElementById('duplicates-results').onclick = function(e) {
    var btn = e.target.closest('button');
    if (!btn) return;
    var path = btn.dataset.path;
    if (path) {
      navigator.clipboard.writeText(path).catch(function() {});
      btn.textContent = '✓ ' + t('common.copied');
      setTimeout(function() { btn.textContent = '📎 ' + t('duplicates.path'); }, 1500);
    }
  };
}

function renderDuplicateResults(groups) {
  var container = document.getElementById('duplicates-results');
  var totalItems = groups.reduce(function(s, g) { return s + g.items.length; }, 0);
  container.innerHTML = '<p style="margin-bottom:10px;">' + tn('duplicates.summary_groups', groups.length) + ', ' + tn('duplicates.summary_items', totalItems) + '</p>'
    + (viewMode === 'flat' ? renderFlat(groups) : renderGroups(groups));
  installThumbnailFallbacks(container);
}

async function loadDuplicates() {
  var token = ++dupToken;
  if (dupController) dupController.abort();
  dupController = new AbortController();
  var signal = dupController.signal;
  var container = document.getElementById('duplicates-results');
  var threshold = parseFloat(document.getElementById('dup-threshold').value);
  var minGroup = parseInt(document.getElementById('dup-min-group')?.value) || 2;
  var neighbors = parseInt(document.getElementById('dup-neighbors')?.value) || 12;
  var sortMode = document.getElementById('dup-sort')?.value || 'similarity';
  container.innerHTML = '<p style="color:var(--text-muted);">' + t('duplicates.searching') + '</p>';
  try {
    var data = await fetchDuplicates(threshold, neighbors, minGroup, { signal });
    if (token !== dupToken) return;
    var groups = sortDuplicateGroups(data.groups, sortMode);
    lastGroups = groups;
    if (!groups.length) {
      container.innerHTML = '<div class="empty-state"><span class="empty-state-icon">≋</span><p>' + t('duplicates.none') + '</p><small>' + (window.__irisCapabilities && window.__irisCapabilities.image_search === false
        ? t('duplicates.none_no_ai')
        : t('duplicates.none_hint')) + '</small></div>';
      return;
    }
    await hydrateMissingThumbnails(groups, signal);
    if (token !== dupToken) return;
    renderDuplicateResults(groups);
  } catch (err) {
    if (token !== dupToken || err?.name === 'AbortError') return;
    container.innerHTML = '<p style="color:var(--accent);">' + escapeHtml(t('common.error', { message: err.message })) + '</p>';
  }
}

function sortDuplicateGroups(groups, mode) {
  if (mode === 'similarity') return groups;
  var direction = mode === 'newest' ? -1 : 1;
  var sorted = groups.map(function(group) {
    return {
      ...group,
      items: [...group.items].sort(function(left, right) {
        return direction * ((left.file_mtime || 0) - (right.file_mtime || 0));
      }),
    };
  });
  return sorted.sort(function(left, right) {
    var leftTimes = left.items.map(function(item) { return item.file_mtime || 0; });
    var rightTimes = right.items.map(function(item) { return item.file_mtime || 0; });
    var leftTime = mode === 'newest' ? Math.max(...leftTimes) : Math.min(...leftTimes);
    var rightTime = mode === 'newest' ? Math.max(...rightTimes) : Math.min(...rightTimes);
    return direction * (leftTime - rightTime);
  });
}

async function hydrateMissingThumbnails(groups, signal) {
  var queue = [];
  groups.forEach(function(group) {
    group.items.forEach(function(item) {
      if (!item.thumbnail_url && item.media_type !== 'audio') queue.push(item);
    });
  });
  if (!queue.length) return;

  var workerCount = Math.min(8, queue.length);
  await Promise.all(Array.from({ length: workerCount }, async function() {
    while (queue.length && !signal?.aborted) {
      var item = queue.shift();
      try {
        var response = await fetch('/api/records/' + item.index, signal ? { signal } : undefined);
        if (!response.ok) throw new Error('API ' + response.status);
        var record = await response.json();
        item.thumbnail_url = record.thumbnail_url || '';
        item.resolved_path = item.resolved_path || record.resolved_path || '';
        item.media_type = item.media_type || record.media_type || '';
      } catch (err) {
        if (err?.name === 'AbortError') return;
        console.warn('Falha ao carregar miniatura da duplicata', item.index, err);
      }
    }
  }));
}

function installThumbnailFallbacks(container) {
  container.querySelectorAll('[data-duplicate-thumb]').forEach(function(image) {
    function showPlaceholder() {
      var fallback = document.createElement('div');
      fallback.className = 'duplicate-thumb-fallback';
      fallback.textContent = t('duplicates.image_unavailable');
      image.replaceWith(fallback);
    }
    function handleError() {
      var fallbackSrc = image.dataset.fallbackSrc;
      if (fallbackSrc) {
        image.removeAttribute('data-fallback-src');
        image.addEventListener('error', showPlaceholder, { once: true });
        image.src = fallbackSrc;
        return;
      }
      showPlaceholder();
    }
    if (image.complete && image.naturalWidth === 0) {
      handleError();
    } else {
      image.addEventListener('error', handleError, { once: true });
    }
  });
}

function mediaUrlFromPath(path) {
  return mediaUrl(path);
}

function renderGroups(groups) {
  return groups.map(function(g) {
    return '<details class="detail-panel" style="margin-bottom:8px;" ' + (g.group_id <= 5 ? 'open' : '') + '>'
      + '<summary>' + t('duplicates.group', { id: g.group_id }) + ' — ' + tn('duplicates.similar_items', g.items.length) + '</summary>'
      + '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;margin-top:8px;">'
      + g.items.map(renderItem).join('')
      + '</div></details>';
  }).join('');
}

function renderFlat(groups) {
  var html = '';
  groups.forEach(function(g) {
    html += '<div style="margin:8px 0;padding:4px 0;border-bottom:1px solid var(--border);"><strong>' + t('duplicates.group', { id: g.group_id }) + '</strong> · ' + tn('duplicates.similar_items', g.items.length) + '</div>';
    html += '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;">';
    html += g.items.map(renderItem).join('');
    html += '</div>';
  });
  return html;
}

function renderItem(item) {
  var thumbHtml;
  var originalUrl = mediaUrlFromPath(item.resolved_path);
  var isImage = !item.media_type || item.media_type === 'image';
  var imageUrl = item.thumbnail_url || (isImage ? originalUrl : '');
  if (imageUrl) {
    var fallbackAttr = isImage && item.thumbnail_url && originalUrl && item.thumbnail_url !== originalUrl
      ? ' data-fallback-src="' + escapeHtml(originalUrl) + '"'
      : '';
    thumbHtml = '<img src="' + escapeHtml(imageUrl) + '" loading="lazy" data-duplicate-thumb'
      + fallbackAttr
      + ' data-lightbox-src="' + escapeHtml(originalUrl) + '"'
      + ' data-lightbox-title="' + escapeHtml(item.arquivo || '') + '"'
      + ' style="width:100%;height:100%;object-fit:cover;">';
  } else {
    thumbHtml = '<div class="duplicate-thumb-fallback">' + t('duplicates.image_unavailable') + '</div>';
  }
  // Build path-copy button via DOM to avoid onclick escaping hazards
  var pathId = 'dup-path-' + item.index;
  var safeScore = (item.score_to_anchor != null) ? item.score_to_anchor.toFixed(4) : '?';
  var safeArquivo = item.arquivo || t('common.unnamed');
  var dateText = item.file_mtime
    ? new Date(item.file_mtime * 1000).toLocaleString(window.irisI18n.locale())
    : t('duplicates.unknown_date');
  return '<div class="media-card" style="font-size:10px;text-align:center;">'
    + '<div class="media-card-img" style="overflow:hidden;">'
    + thumbHtml
    + '</div>'
    + '<div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding:2px;" title="' + escapeHtml(safeArquivo) + '">' + escapeHtml(safeArquivo.slice(0, 35)) + '</div>'
    + '<div style="color:var(--text-muted);">' + t('duplicates.score', { score: safeScore }) + '</div>'
    + '<div style="color:var(--text-muted);">' + escapeHtml(dateText) + '</div>'
    + '<div style="margin-top:2px;display:flex;gap:4px;justify-content:center;flex-wrap:wrap;">'
    + '<button class="btn" style="font-size:9px;padding:1px 4px;" onclick="window.dispatchEvent(new CustomEvent(\'iris:similar\',{detail:{index:' + item.index + '}}))">🔍 ' + t('duplicates.similar') + '</button>'
    + '<button class="btn" style="font-size:9px;padding:1px 4px;" onclick="window.dispatchEvent(new CustomEvent(\'iris:detail\',{detail:{index:' + item.index + '}}))">📋 ' + t('duplicates.details') + '</button>'
    + '<button class="btn" style="font-size:9px;padding:1px 4px;" id="' + pathId + '" data-path="' + escapeHtml(item.resolved_path || '') + '">📎 ' + t('duplicates.path') + '</button>'
    + '</div></div>';
}
