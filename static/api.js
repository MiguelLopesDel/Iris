const { t, tn } = window.irisI18n;
/* ── Iris API client ────────────────────────────────────────────────────────
   All fetch wrappers. Every module imports from here. */

// ── Helpers ──────────────────────────────────────────────────────────────

async function apiGet(path, params = {}, { signal } = {}) {
  const url = new URL(path, window.location.origin);
  for (const [k, v] of Object.entries(params)) {
    if (v !== '' && v !== undefined && v !== null) url.searchParams.set(k, v);
  }
  const res = await fetch(url, signal ? { signal } : undefined);
  if (res.status === 401) { window.location.assign('/login'); throw new Error(t('common.session_expired')); }
  if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`);
  return res.json();
}

async function apiPost(path, body = {}, { signal } = {}) {
  const fd = new FormData();
  for (const [k, v] of Object.entries(body)) {
    if (v !== undefined && v !== null) fd.append(k, v);
  }
  const res = await fetch(path, signal ? { method: 'POST', body: fd, signal } : { method: 'POST', body: fd });
  if (res.status === 401) { window.location.assign('/login'); throw new Error(t('common.session_expired')); }
  if (!res.ok) {
    const error = new Error(`API ${res.status}: ${await res.text()}`);
    error.status = res.status;
    throw error;
  }
  return res.json();
}

async function apiDelete(path, body = {}, { signal } = {}) {
  const fd = new FormData();
  for (const [k, v] of Object.entries(body)) {
    if (v !== undefined && v !== null) fd.append(k, v);
  }
  const res = await fetch(path, signal ? { method: 'DELETE', body: fd, signal } : { method: 'DELETE', body: fd });
  if (res.status === 401) { window.location.assign('/login'); throw new Error(t('common.session_expired')); }
  if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`);
  return res.json();
}

async function apiFilePost(path, formData, { signal } = {}) {
  const res = await fetch(path, signal ? { method: 'POST', body: formData, signal } : { method: 'POST', body: formData });
  if (res.status === 401) { window.location.assign('/login'); throw new Error(t('common.session_expired')); }
  if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`);
  return res.json();
}

// An item is addressed by its position in the catalogue, which changes when an
// earlier one leaves or returns. `dbId`, its lasting id, names the item meant:
// the server then answers for it wherever it is, never for the one that took
// its place.

/** One item of the catalogue, whole. */
export async function fetchRecord(index, { dbId, signal } = {}) {
  return apiGet(`/api/records/${index}`, { db_id: dbId }, { signal });
}

export async function renameRecord(index, name, dbId) {
  const body = new URLSearchParams({ name });
  if (dbId) body.set('db_id', dbId);
  const res = await fetch(`/api/records/${index}/rename`, { method: 'POST', body });
  if (res.status === 401) { window.location.assign('/login'); throw new Error(t('common.session_expired')); }
  const answer = await res.json().catch(() => ({}));
  // The server's own words: a name already taken, a character it refuses.
  if (!res.ok) throw new Error(answer.detail || t('detail.rename_failed'));
  return answer;
}

/** Adds an item to an album, or takes it out. */
export async function setAlbumMember(collectionId, dbId, member) {
  return apiPost(`/api/collections/${collectionId}/members${member ? '' : '/remove'}`, { db_ids: String(dbId) });
}

/** Says an item does show a concept, or does not. */
export async function setConceptMatch(conceptId, dbId, matches) {
  return apiPost(`/api/concepts/${conceptId}/${matches ? 'confirm' : 'reject'}`, { db_ids: String(dbId) });
}

export async function listDevices() {
  return apiGet('/api/sync/devices');
}

export async function disconnectDevice(id) {
  return apiDelete(`/api/sync/devices/${encodeURIComponent(id)}`);
}

// ── Info ──────────────────────────────────────────────────────────────────

export async function fetchInfo({ checkMissing = false } = {}) {
  return apiGet('/api/info', { check_missing: checkMissing ? 1 : '' });
}

export async function updateSettings(data) {
  return apiPost('/api/settings', data);
}

export async function browseFilesystem(path = '') {
  return apiGet('/api/filesystem', { path });
}

export async function openFolder(path) {
  return apiPost('/api/open-folder', { path });
}

export async function createUser(data) {
  return apiPost('/api/auth/users', data);
}

// ── Instance settings (administrators) ────────────────────────────────────

async function apiJson(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (res.status === 401) { window.location.assign('/login'); throw new Error(t('common.session_expired')); }
  if (!res.ok) {
    let detail = await res.text();
    try { detail = JSON.parse(detail).detail || detail; } catch { /* plain text */ }
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}

export async function getInstanceSettings() {
  return apiGet('/api/admin/settings');
}

export async function saveInstanceSettings(values) {
  return apiJson('PUT', '/api/admin/settings', values);
}

// ── AI processing ─────────────────────────────────────────────────────────

export async function getAdminAi() {
  return apiGet('/api/admin/ai');
}

export async function getMyAi() {
  return apiGet('/api/me/ai');
}

// The language this account's annotations are translated into (source: chosen | interface).
export async function setAnnotationLanguage(language, source = 'chosen') {
  return apiJson('PUT', '/api/me/ai/annotation-language', { language, source });
}

export async function setMyAi(enabled) {
  return apiJson('PUT', '/api/me/ai', { enabled });
}

export async function forgetMyAi() {
  return apiJson('POST', '/api/me/ai/forget', {});
}

export async function redoMyItem(dbId) {
  return apiJson('POST', `/api/me/ai/items/${encodeURIComponent(dbId)}/redo`, {});
}

export async function redoMyFaces() {
  return apiJson('POST', '/api/me/ai/faces/redo', {});
}

export async function setMyAiPaused(paused) {
  return apiJson('PUT', '/api/me/ai/pause', { paused });
}

export async function setMyFaces(enabled, erase = false) {
  return apiJson('PUT', '/api/me/ai/faces', { enabled, erase });
}

export async function getMyWorkers() {
  return apiGet('/api/me/ai/workers');
}

export async function setMyWorkerPaused(deviceId, paused) {
  return apiJson('POST', `/api/me/ai/workers/${encodeURIComponent(deviceId)}/pause`, { paused });
}

export async function setWorkerPaused(deviceId, paused) {
  return apiJson('POST', `/api/admin/ai/workers/${encodeURIComponent(deviceId)}/pause`, { paused });
}

export async function forgetWorkerResults(deviceId) {
  return apiJson('POST', `/api/admin/ai/workers/${encodeURIComponent(deviceId)}/forget`, {});
}

export async function finishMigration() {
  return apiJson('POST', '/api/admin/ai/migration/finish', {});
}

export async function retryFailedAi() {
  return apiJson('POST', '/api/admin/ai/failed/retry', {});
}

export async function unloadSearchModel() {
  return apiJson('POST', '/api/admin/ai/search-model/unload', {});
}

// ── Shared spaces ─────────────────────────────────────────────────────────

const spaceUrl = (id, rest = '') => `/api/spaces/${encodeURIComponent(id)}${rest}`;

export async function listSpaces() {
  return apiGet('/api/spaces');
}

export async function createSpace(name) {
  return apiJson('POST', '/api/spaces', { name });
}

export async function getSpace(id) {
  return apiGet(spaceUrl(id));
}

export async function getSpaceStorage(id) {
  return apiGet(spaceUrl(id, '/storage'));
}

export async function listSpaceMembers(id) {
  return apiGet(spaceUrl(id, '/members'));
}

export async function addSpaceMember(id, username, role) {
  return apiJson('POST', spaceUrl(id, '/members'), { username, role });
}

export async function changeSpaceMemberRole(id, userId, role) {
  return apiJson('PATCH', spaceUrl(id, `/members/${encodeURIComponent(userId)}`), { role });
}

export async function removeSpaceMember(id, userId) {
  return apiJson('DELETE', spaceUrl(id, `/members/${encodeURIComponent(userId)}`));
}

export async function listSpaceItems(id, { before = null, limit = 60 } = {}) {
  return apiGet(spaceUrl(id, '/items'), { before, limit });
}

export async function addSpaceItem(id, recordId) {
  return apiJson('POST', spaceUrl(id, '/items'), { record_id: recordId });
}

export async function removeSpaceItem(id, itemId) {
  return apiJson('DELETE', spaceUrl(id, `/items/${encodeURIComponent(itemId)}`));
}

export async function saveSpaceItem(id, itemId) {
  return apiJson('POST', spaceUrl(id, `/items/${encodeURIComponent(itemId)}/save`));
}

export async function searchSpace(id, q, { limit = 60 } = {}) {
  return apiGet(spaceUrl(id, '/search'), { q, limit });
}

export async function listSpaceAlbums(id) {
  return apiGet(spaceUrl(id, '/albums'));
}

export async function createSpaceAlbum(id, name) {
  return apiJson('POST', spaceUrl(id, '/albums'), { name });
}

export async function renameSpaceAlbum(id, albumId, name) {
  return apiJson('PATCH', spaceUrl(id, `/albums/${encodeURIComponent(albumId)}`), { name });
}

export async function deleteSpaceAlbum(id, albumId) {
  return apiJson('DELETE', spaceUrl(id, `/albums/${encodeURIComponent(albumId)}`));
}

export async function listAlbumItems(id, albumId, { before = null, limit = 60 } = {}) {
  return apiGet(spaceUrl(id, `/albums/${encodeURIComponent(albumId)}/items`), { before, limit });
}

export async function addToSpaceAlbum(id, albumId, itemIds) {
  return apiJson('POST', spaceUrl(id, `/albums/${encodeURIComponent(albumId)}/items`), { item_ids: itemIds });
}

export async function removeFromSpaceAlbum(id, albumId, itemId) {
  return apiJson('DELETE', spaceUrl(id, `/albums/${encodeURIComponent(albumId)}/items/${encodeURIComponent(itemId)}`));
}

export async function listSpaceTrash(id, { before = null, limit = 60 } = {}) {
  return apiGet(spaceUrl(id, '/trash'), { before, limit });
}

export async function restoreSpaceItem(id, itemId) {
  return apiJson('POST', spaceUrl(id, `/trash/${encodeURIComponent(itemId)}/restore`));
}

export async function getBackupStatus() {
  return apiGet('/api/admin/backups');
}

export async function startBackup({ pin = false } = {}) {
  return apiJson('POST', '/api/admin/backups', { pin });
}

export async function getUpdateStatus() {
  return apiGet('/api/admin/update');
}

export async function checkForUpdate() {
  return apiJson('POST', '/api/admin/update/check');
}

export async function applyUpdate() {
  return apiJson('POST', '/api/admin/update/apply');
}

export async function resetInstanceSetting(key) {
  return apiJson('DELETE', `/api/admin/settings/${encodeURIComponent(key)}`);
}

// ── Records ───────────────────────────────────────────────────────────────

/** Marks or unmarks an item with a heart. */
export async function setFavorite(idx, favorite, dbId) {
  return apiPost(`/api/records/${idx}/favorite`, { favorite: favorite ? 'true' : 'false', db_id: dbId });
}

/** Earlier years' media from this date; `date` is the viewer's own day (YYYY-MM-DD). */
export async function fetchOnThisDay(date, perYear = 12) {
  return apiGet('/api/records/on-this-day', { date, per_year: perYear, ...GRID });
}

// Lists and searches ask for what a grid shows only (``light``): the items'
// text is not read for them, and the viewer asks for it item by item
// (/api/records/{index}).
const GRID = { light: 1 };

/** A page of the library; ``filters`` takes the endpoint's own parameters
 * (media_type, album, date_from, date_to, location, source, person_id,
 * collection_ids, concept_ids). */
export async function fetchRecords(page = 1, perPage = 24, sortBy = 'importacao', sortAsc = 0, filters = {}, requestOptions = {}) {
  return apiGet('/api/records', { page, per_page: perPage, sort_by: sortBy, sort_asc: sortAsc, ...filters, ...GRID }, requestOptions);
}

/** What the filter panel offers: the library's years, places and sources. */
export async function fetchSearchFacets() {
  return apiGet('/api/search/facets');
}

/** The albums the library makes by itself, with size and cover. */
export async function fetchSmartAlbums() {
  return apiGet('/api/albums/smart');
}

/** A token that changes when media is added or removed; cheap enough to poll. */
export async function fetchLibraryVersion() {
  return apiGet('/api/records/version');
}

// ── Search ────────────────────────────────────────────────────────────────

export async function searchText(q, options = {}, requestOptions = {}) {
  return apiGet('/api/search', { q, ...options, ...GRID }, requestOptions);
}

// Words in the items' text (fields: all, or written = OCR and file name); no model.
export async function searchWords(q, fields = 'all', options = {}, requestOptions = {}) {
  return apiGet('/api/search/words', { q, fields, ...options, ...GRID }, requestOptions);
}

// Iris's annotations by what they mean; strict keeps only the clearly related ones.
export async function searchMeaning(q, strict = true, options = {}, requestOptions = {}) {
  return apiGet('/api/search/meaning', { q, strict, ...options, ...GRID }, requestOptions);
}

export async function searchFilename(q, options = {}, requestOptions = {}) {
  return apiGet('/api/search/filename', { q, ...options, ...GRID }, requestOptions);
}

export async function searchImage(file, options = {}, requestOptions = {}) {
  const fd = new FormData();
  fd.append('file', file);
  for (const [k, v] of Object.entries({ ...options, ...GRID })) {
    if (v !== '' && v !== undefined && v !== null) fd.append(k, v);
  }
  return apiFilePost('/api/search/image', fd, requestOptions);
}

export async function searchSimilar(idx, options = {}, requestOptions = {}) {
  return apiGet(`/api/search/similar/${idx}`, { ...options, ...GRID }, requestOptions);
}

export async function searchFace(file, options = {}, requestOptions = {}) {
  const fd = new FormData();
  fd.append('file', file);
  for (const [k, v] of Object.entries({ ...options, ...GRID })) {
    if (v !== '' && v !== undefined && v !== null) fd.append(k, v);
  }
  return apiFilePost('/api/search/face', fd, requestOptions);
}

export async function searchFaceByRecord(idx, options = {}, requestOptions = {}) {
  return apiGet(`/api/search/face/by-record/${idx}`, { ...options, ...GRID }, requestOptions);
}

export async function searchFaceByFace(faceId, options = {}, requestOptions = {}) {
  return apiGet(`/api/search/face/by-face/${faceId}`, { ...options, ...GRID }, requestOptions);
}

export async function searchRandom(n = 20, requestOptions = {}) {
  return apiGet('/api/search/random', { n, ...GRID }, requestOptions);
}

// ── Collections ───────────────────────────────────────────────────────────

export async function listCollections(requestOptions = {}) {
  return apiGet('/api/collections', {}, requestOptions);
}

export async function createCollection(name) {
  return apiPost('/api/collections', { name });
}

export async function renameCollection(id, name) {
  return apiPost(`/api/collections/${id}/rename`, { name });
}

export async function deleteCollection(id) {
  return apiPost(`/api/collections/${id}/delete`);
}

export async function getCollectionMembers(id) {
  return apiGet(`/api/collections/${id}/members`, GRID);
}

export async function addCollectionMembers(id, dbIds) {
  return apiPost(`/api/collections/${id}/members`, { db_ids: dbIds.join(',') });
}

export async function removeCollectionMembers(id, dbIds) {
  return apiPost(`/api/collections/${id}/members/remove`, { db_ids: dbIds.join(',') });
}

// ── Concepts ──────────────────────────────────────────────────────────────

export async function listConcepts(requestOptions = {}) {
  return apiGet('/api/concepts', {}, requestOptions);
}

export async function createConceptWithReferences(data, files) {
  const fd = new FormData();
  for (const [key, value] of Object.entries(data)) fd.append(key, value);
  Array.from(files).forEach(file => fd.append('files', file));
  const res = await fetch('/api/concepts/with-references', { method: 'POST', body: fd });
  if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`);
  return res.json();
}

export async function updateConcept(id, data) {
  return apiPost(`/api/concepts/${id}/update`, data);
}

export async function deleteConcept(id) {
  return apiPost(`/api/concepts/${id}/delete`);
}

export async function findConceptMatches(id, topK = 80, minScore = 0.65) {
  return apiGet(`/api/concepts/${id}/matches`, { top_k: topK, min_score: minScore });
}

export async function getConceptReferences(id) {
  return apiGet(`/api/concepts/${id}/references`);
}

export async function addConceptReferences(conceptId, files) {
  const fd = new FormData();
  Array.from(files).forEach(file => fd.append('files', file));
  const res = await fetch(`/api/concepts/${conceptId}/references/batch`, { method: 'POST', body: fd });
  if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`);
  return res.json();
}

export async function deleteConceptReference(conceptId, refId) {
  return apiPost(`/api/concepts/${conceptId}/references/${refId}/delete`);
}

export async function getConceptAssociations(id, page = 1, perPage = 30) {
  return apiGet(`/api/concepts/${id}/associations`, { page, per_page: perPage });
}

export async function confirmConceptMedia(conceptId, dbIds) {
  return apiPost(`/api/concepts/${conceptId}/confirm`, { db_ids: dbIds.join(',') });
}

export async function rejectConceptMedia(conceptId, dbIds) {
  return apiPost(`/api/concepts/${conceptId}/reject`, { db_ids: dbIds.join(',') });
}

// ── Pessoas (rostos) ──────────────────────────────────────────────────────

export async function listPersons(options = false) {
  const opts = typeof options === 'object' && options !== null ? options : { includeSingle: Boolean(options) };
  const params = {};
  if (opts.includeSingle) params.include_single = 'true';
  if (opts.namedOnly) params.named_only = 'true';
  return apiGet('/api/persons', params);
}

// The photos that are documents (ID cards, receipts…), by kind.
export async function fetchDocumentKinds() {
  return apiGet('/api/documents', GRID);
}

export async function fetchDocumentsOfKind(kind, page = 1) {
  return apiGet(`/api/documents/${encodeURIComponent(kind)}`, { page, per_page: 500, ...GRID });
}

export async function setCollectionCover(id, dbId) {
  return apiPost(`/api/collections/${id}/cover`, { db_id: dbId });
}

export async function getPersonMedia(id, requestOptions = {}) {
  return apiGet(`/api/persons/${id}/media`, { limit: 5000, ...GRID }, requestOptions);
}

export async function renamePerson(id, name) {
  return apiPost(`/api/persons/${id}/rename`, { name });
}

export async function mergePersons(sourceId, targetId) {
  return apiPost('/api/persons/merge', { source_id: sourceId, target_id: targetId });
}

export async function deletePerson(id) {
  return apiPost(`/api/persons/${id}/delete`, {});
}

export async function createPerson(name) {
  return apiPost('/api/persons', { name });
}

export async function clusterFaces(recluster = false) {
  return apiPost('/api/persons/cluster', { recluster: recluster ? 'true' : 'false' });
}

export async function assignFacePerson(faceId, { personId = null, name = '' } = {}) {
  const payload = {};
  if (personId != null) payload.person_id = String(personId);
  if (name) payload.name = name;
  return apiPost(`/api/faces/${faceId}/person`, payload);
}

// "Not this person": the face leaves its person, and grouping never puts it back.
export async function rejectFace(faceId) {
  return apiPost(`/api/faces/${faceId}/reject`);
}

// Mark a person on media by hand (also where no face was detected); ids are db ids.
export async function addPersonMedia(personId, mediaIds) {
  return apiJson('POST', `/api/persons/${personId}/media/add`, { media_ids: mediaIds });
}

// "Not this person" for whole media: their faces are refused, marks removed.
export async function removePersonMedia(personId, mediaIds) {
  return apiJson('POST', `/api/persons/${personId}/media/remove`, { media_ids: mediaIds });
}

export async function getRecordFaces(idx, { dbId, ...requestOptions } = {}) {
  return apiGet(`/api/records/${idx}/faces`, { db_id: dbId }, requestOptions);
}

export async function getRecordMetadata(idx, { dbId, ...requestOptions } = {}) {
  return apiGet(`/api/records/${idx}/metadata`, { db_id: dbId }, requestOptions);
}

export function faceThumbUrl(faceId) {
  return `/api/faces/${faceId}/thumb`;
}

// ── Duplicates ────────────────────────────────────────────────────────────

export async function fetchDuplicates(threshold = 0.985, maxNeighbors = 12, minGroupSize = 2, requestOptions = {}) {
  return apiGet('/api/duplicates', {
    threshold,
    max_neighbors: maxNeighbors,
    min_group_size: minGroupSize,
  }, requestOptions);
}

// ── System operations ────────────────────────────────────────────────────

export async function startImport(formData) {
  const res = await fetch('/api/import', { method: 'POST', body: formData });
  if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`);
  return res.json();
}

export async function getImportStatus() {
  return apiGet('/api/import/status');
}

export async function getImportSuggestions(jobId = '') {
  return apiGet('/api/import/suggestions', { job_id: jobId });
}

export async function createCollectionFromSuggestion(name, dbIds) {
  return apiPost('/api/collections/from-suggestion', {
    name,
    db_ids: Array.isArray(dbIds) ? dbIds.join(',') : dbIds,
  });
}

export async function getBackupConfig() {
  return apiGet('/api/backup/config');
}

export async function saveBackupConfig({ backupDir = '', backupAuto = true, keepLast = 10, mediaOriginalsRoot = 'media' }) {
  return apiPost('/api/backup/config', {
    backup_dir: backupDir,
    backup_auto: backupAuto ? 'true' : 'false',
    backup_keep_last: keepLast,
    media_originals_root: mediaOriginalsRoot,
  });
}

export async function listSnapshots() {
  return apiGet('/api/backup/snapshots');
}

export async function createSnapshot(reason = 'manual') {
  return apiPost('/api/backup/snapshot', { reason });
}

export async function restoreSnapshot(snapshotId, mode = 'overlay') {
  return apiPost('/api/backup/restore', { snapshot_id: snapshotId, mode, confirm: 'true' });
}

export async function reconcileMedia() {
  return apiPost('/api/backup/media/reconcile', {});
}

export async function exportMedia() {
  return apiPost('/api/backup/media/export', {});
}

// ── Import review (deduplication quarantine) ───────────────────────────────

export async function getImportReview(detection = '', limit = 200, offset = 0) {
  return apiGet('/api/import/review', { detection, limit, offset });
}

export async function resolveImportReview({ ids = [], detection = '', action = 'ignore' }) {
  return apiPost('/api/import/review/resolve', {
    ids: ids.join(','),
    detection,
    action,
  });
}

// ── Trash ─────────────────────────────────────────────────────────────────

export async function listTrash({ before = null, limit = 60 } = {}) {
  return apiGet('/api/trash/items', { before, limit });
}

export async function restoreTrash(ids) {
  return apiJson('POST', '/api/trash/restore', { ids });
}

export async function trashRecords(dbIds) {
  return apiPost('/api/trash', { db_ids: dbIds.join(',') });
}

// ── Web enrichment ────────────────────────────────────────────────────────

export async function createEnrichmentJob(dbIds, force = false, config = {}, research = false) {
  return apiPost('/api/enrichment/jobs', {
    db_ids: dbIds.join(','),
    force: force ? '1' : '',
    research: research ? '1' : '',
    llm_backend: config.backend || '',
    llm_model: config.model || '',
    webchat_temporary: config.temporary ? '1' : '0',
  });
}

export async function getEnrichmentJob(jobId) {
  return apiGet(`/api/enrichment/jobs/${jobId}`);
}

export async function listEnrichmentSuggestions(status = 'pending') {
  return apiGet('/api/enrichment/suggestions', { status });
}

export async function applyEnrichmentSuggestion(id, fields) {
  return apiPost(`/api/enrichment/suggestions/${id}/apply`, { fields: fields.join(',') });
}

export async function rejectEnrichmentSuggestion(id) {
  return apiPost(`/api/enrichment/suggestions/${id}/reject`, {});
}

// ── Utilities ─────────────────────────────────────────────────────────────

// The search box got the focus: the server starts loading the search model in
// the background (or does nothing when it is loaded, off, or memory is short).
// True when it started; never throws: it is only a head start.
export async function warmSearchModel() {
  try {
    return (await fetch('/api/search/warm', { method: 'POST' })).status === 202;
  } catch {
    return false;
  }
}

export function debounce(fn, ms) {
  let timer;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

const _HTML_ESCAPE = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

export function escapeHtml(str) {
  return String(str ?? '').replace(/[&<>"']/g, (ch) => _HTML_ESCAPE[ch]);
}

export function mediaUrl(path) {
  if (!path) return '';
  const normalized = String(path).replace(/^\/+/, '');
  return '/media/' + normalized.split('/').map(encodeURIComponent).join('/');
}
