/* ── Iris App controller ───────────────────────────────────────────────────
   Tab routing, sidebar filters, selection state, floating panel. */

import {
  addCollectionMembers,
  applyEnrichmentSuggestion,
  createCollection,
  createEnrichmentJob,
  escapeHtml,
  fetchInfo,
  setAnnotationLanguage,
  fetchLibraryVersion,
  fetchOnThisDay,
  fetchRecord,
  fetchRecords,
  getEnrichmentJob,
  listEnrichmentSuggestions,
  listCollections,
  listConcepts,
  listTrash,
  openFolder,
  rejectEnrichmentSuggestion,
  addPersonMedia,
  removePersonMedia,
  trashRecords
} from './api.js?v=76';
import { initGallery, invalidateCache, onLibraryChanged, runGallerySimilar, runGalleryRandom, runGalleryFaceSearch, runGalleryPerson, runGalleryFaceByFace, runGalleryFaceByRecord, warmSearchOnFocus } from './gallery.js?v=85';
import { browseOnly } from './gallery_filters.js?v=14';
import { openDetail } from './detail.js?v=38';
import { albumNameError, initCollections, showAlbumNext } from './collections.js?v=64';
import { initConcepts } from './concepts.js?v=55';
import { initDuplicates } from './duplicates.js?v=54';
import { initSystem, uploadDroppedFiles } from './system.js?v=103';
import { choosePersonToMark, initPersons } from './persons.js?v=26';
import { initImportReview } from './import-review.js?v=26';
import { chooseSpaceFor, initSpaces } from './spaces.js?v=25';
import { initTrash } from './trash.js?v=21';
import { confirmModal, toast } from './ui.js?v=21';
import { announceUpdate } from './updates.js?v=20';
const { t, tn } = window.irisI18n;

window.__irisSelection = window.__irisSelection || new Map();

// ── Full-screen image viewer ─────────────────────────────────────────────

var lightbox = document.getElementById('image-lightbox');
var lightboxImage = document.getElementById('image-lightbox-image');
var lightboxTitle = document.getElementById('image-lightbox-title');
var lightboxOriginal = document.getElementById('image-lightbox-original');

function openImageLightbox(src, title) {
  if (!src) return;
  lightboxImage.src = src;
  lightboxImage.alt = title || t('app.zoomed_image');
  lightboxTitle.textContent = title || '';
  lightboxOriginal.href = src;
  lightbox.classList.add('open');
  lightbox.setAttribute('aria-hidden', 'false');
  document.body.classList.add('lightbox-open');
  document.getElementById('image-lightbox-close').focus();
}

function closeImageLightbox() {
  lightbox.classList.remove('open');
  lightbox.setAttribute('aria-hidden', 'true');
  document.body.classList.remove('lightbox-open');
  lightboxImage.removeAttribute('src');
}

document.addEventListener('click', function(event) {
  var image = event.target.closest('img[data-lightbox-src]');
  if (image) {
    event.preventDefault();
    event.stopPropagation();
    openImageLightbox(image.dataset.lightboxSrc, image.dataset.lightboxTitle || image.alt);
  }
});

document.getElementById('image-lightbox-close').addEventListener('click', closeImageLightbox);
lightbox.addEventListener('click', function(event) {
  if (event.target === lightbox || event.target.classList.contains('image-lightbox-stage')) {
    closeImageLightbox();
  }
});

document.addEventListener('click', async function(event) {
  var button = event.target.closest('button[data-open-folder]');
  if (!button) return;
  event.preventDefault();
  button.disabled = true;
  try {
    await openFolder(button.dataset.openFolder);
    toast(t('app.folder_opened'), 'success');
  } catch (err) {
    toast(t('app.folder_open_failed', { message: err.message }), 'error');
  } finally {
    button.disabled = false;
  }
});

// ── Tab routing ──────────────────────────────────────────────────────────

// A shortcut to one control on a tab (the upload, say), not just the tab. The
// tab loads its content after it shows, which moves the target down; keep it
// in view while that settles.
function revealWhileLoading(target) {
  // A settings card shows only on its own page: open that page first.
  var page = target.closest('[data-settings-page]');
  if (page) document.dispatchEvent(new CustomEvent('iris:settings-page', { detail: page.dataset.settingsPage }));
  var center = function() { target.scrollIntoView({ block: 'center' }); };
  center();
  if (typeof ResizeObserver === 'undefined') return;
  var observer = new ResizeObserver(center);
  observer.observe(target.closest('.tab-pane') || document.body);
  setTimeout(function() { observer.disconnect(); }, 1500);
}

var pendingHash = null;
var PRIMARY_TABS = ['home', 'gallery', 'search', 'collections', 'persons', 'spaces'];

// "Mais" in the top bar: a menu of the places without a tab of their own.
function setMoreMenu(open) {
  var button = document.getElementById('tabs-more-button');
  var menu = document.getElementById('tabs-more-menu');
  if (!button || !menu) return;
  menu.hidden = !open;
  button.setAttribute('aria-expanded', String(open));
}

function bindMoreMenu() {
  var button = document.getElementById('tabs-more-button');
  var menu = document.getElementById('tabs-more-menu');
  if (!button || !menu) return;
  var items = function() { return Array.from(menu.querySelectorAll('[role="menuitem"]')).filter(function(item) { return !item.hidden; }); };
  button.addEventListener('click', function(event) {
    event.stopPropagation();
    setMoreMenu(menu.hidden);
    if (!menu.hidden) items()[0]?.focus();
  });
  menu.addEventListener('click', function() { setMoreMenu(false); });
  menu.addEventListener('keydown', function(event) {
    var list = items();
    var at = list.indexOf(document.activeElement);
    var keys = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: list.length - 1 }; // i18n-ignore: key names
    if (event.key in keys) {
      event.preventDefault();
      list[(keys[event.key] + list.length) % list.length]?.focus();
    } else if (event.key === 'Escape' || event.key === 'Tab') {
      setMoreMenu(false);
      if (event.key === 'Escape') button.focus();
    }
  });
  document.addEventListener('click', function(event) {
    if (!menu.hidden && !menu.contains(event.target)) setMoreMenu(false);
  });
}

function switchTab(name) {
  var paneName = name === 'search' ? 'gallery' : name;
  var section = null;
  if (!document.getElementById('tab-' + paneName)) {
    // An address naming a section (#update-settings, a settings link followed
    // before the page finished loading) opens its tab there, not the home page.
    var named = name ? document.getElementById(name) : null;
    var host = named && named.closest('.tab-pane');
    if (host) {
      section = named;
      name = paneName = host.id.slice('tab-'.length);
    } else {
      name = 'home';
      paneName = 'home';
    }
  }
  var viewMeta = {
    home: {
      kicker: t('view.home_kicker'),
      title: t('view.home_title'),
      description: t('view.home_description')
    },
    gallery: {
      kicker: t('view.gallery_kicker'),
      title: t('view.gallery_title'),
      description: t('view.gallery_description')
    },
    search: {
      kicker: t('view.search_kicker'),
      title: t('view.search_title'),
      description: t('view.search_description')
    },
    organize: {
      kicker: t('view.organize_kicker'),
      title: t('view.organize_title'),
      description: t('view.organize_description')
    },
    trash: {
      kicker: t('view.trash_kicker'),
      title: t('view.trash_title'),
      description: t('view.trash_description')
    },
    spaces: {
      kicker: t('view.spaces_kicker'),
      title: t('view.spaces_title'),
      description: t('view.spaces_description')
    },
    collections: {
      kicker: t('view.collections_kicker'),
      title: t('view.collections_title'),
      description: t('view.collections_description')
    },
    concepts: {
      kicker: t('view.concepts_kicker'),
      title: t('view.concepts_title'),
      description: t('view.concepts_description')
    },
    persons: {
      kicker: t('view.persons_kicker'),
      title: t('view.persons_title'),
      description: t('view.persons_description')
    },
    duplicates: {
      kicker: t('view.duplicates_kicker'),
      title: t('view.duplicates_title'),
      description: t('view.duplicates_description')
    },
    system: {
      kicker: t('view.system_kicker'),
      title: t('view.system_title'),
      description: t('view.system_description')
    }
  };
  // Per-tab sidebar hint (the search filters only affect the gallery, so they
  // are hidden elsewhere and replaced by a short context block).
  var sidebarHints = {
    collections: t('hint.collections'),
    spaces: t('hint.spaces'),
    concepts: t('hint.concepts'),
    persons: t('hint.persons'),
    duplicates: t('hint.duplicates'),
    system: t('hint.system')
  };
  var meta = viewMeta[name] || viewMeta.home;
  document.querySelectorAll('[data-scope="gallery"]').forEach(function(el) {
    el.hidden = name !== 'gallery' && name !== 'search';
  });
  var tabContext = document.getElementById('sidebar-tab-context');
  if (tabContext) {
    if (name !== 'gallery' && sidebarHints[name]) {
      tabContext.innerHTML = '<span class="eyebrow">' + meta.title + '</span><p>' + sidebarHints[name] + '</p>';
      tabContext.hidden = false;
    } else {
      tabContext.hidden = true;
    }
  }
  // The tab that lights up: its own, or "Mais" for what lives in that menu.
  var navKey = PRIMARY_TABS.indexOf(name) >= 0 ? name : 'more';
  document.querySelectorAll('[data-primary-tab], [data-nav-key]').forEach(function(button) {
    button.classList.toggle('active', (button.dataset.navKey || button.dataset.primaryTab) === navKey);
  });
  setMoreMenu(false);
  var pane = document.getElementById('tab-' + paneName);
  // Leave the current pane alone: removing and re-adding "active" restarts its
  // entrance animation, and setting the hash below calls this again.
  document.querySelectorAll('.tab-pane').forEach(p => { if (p !== pane) p.classList.remove('active'); });
  if (pane) pane.classList.add('active');
  if (name === 'home') { loadHomeRecent(); loadHomeMemories(); }
  if (name === 'gallery' || name === 'search') initGallery();
  if (name === 'collections') initCollections();
  if (name === 'spaces') initSpaces();
  if (name === 'trash') initTrash();
  if (name === 'concepts') initConcepts();
  if (name === 'persons') initPersons();
  if (name === 'duplicates') initDuplicates();
  if (name === 'system') { initSystem(); initImportReview(); }
  document.getElementById('view-kicker').textContent = meta.kicker;
  document.getElementById('view-title').textContent = meta.title;
  document.getElementById('view-description').textContent = meta.description;
  document.body.dataset.view = name;
  document.getElementById('sidebar-toggle').hidden = name !== 'gallery' && name !== 'search';
  document.body.classList.remove('sidebar-open');
  document.getElementById('sidebar-toggle').setAttribute('aria-expanded', 'false');
  var targetHash = '#' + name;
  if (window.location.hash !== targetHash) {
    pendingHash = targetHash;
    window.location.hash = name;
  }
  if (section) revealWhileLoading(section);
}

var homeLoaded = false;

// ── Live library updates ────────────────────────────────────────────────
// A phone's uploads appear in an open page without a reload: while the page
// is visible, ask the server every few seconds whether the library changed
// (a token, no records), and right away when the tab comes back into view.
var LIBRARY_POLL_MS = 8000;
var LIBRARY_POLL_MAX_MS = 64000;
var libraryVersion = null;
var libraryPollTimer = null;
var libraryPollInFlight = false;
var libraryPollErrors = 0;

function scheduleLibraryPoll(delayMs) {
  if (libraryPollTimer) clearTimeout(libraryPollTimer);
  libraryPollTimer = null;
  if (document.visibilityState !== 'visible') return;
  libraryPollTimer = setTimeout(checkLibraryVersion, delayMs);
}

async function checkLibraryVersion() {
  if (document.visibilityState !== 'visible') {
    if (libraryPollTimer) { clearTimeout(libraryPollTimer); libraryPollTimer = null; }
    return;
  }
  if (libraryPollInFlight) return;
  if (libraryPollTimer) { clearTimeout(libraryPollTimer); libraryPollTimer = null; }
  libraryPollInFlight = true;
  var data;
  try {
    data = await fetchLibraryVersion();
    libraryPollErrors = 0;
  } catch (_) {
    libraryPollErrors += 1;
    libraryPollInFlight = false;
    scheduleLibraryPoll(Math.min(LIBRARY_POLL_MAX_MS, LIBRARY_POLL_MS * Math.pow(2, libraryPollErrors)));
    return;
  }
  libraryPollInFlight = false;
  if (libraryVersion === null || data.version === libraryVersion) {
    libraryVersion = data.version;
    scheduleLibraryPoll(LIBRARY_POLL_MS);
    return;
  }
  libraryVersion = data.version;
  homeLoaded = false;
  if (document.body.dataset.view === 'home') loadHomeRecent();
  onLibraryChanged();
  scheduleLibraryPoll(LIBRARY_POLL_MS);
}

document.addEventListener('visibilitychange', function() {
  if (document.visibilityState === 'visible') {
    libraryPollErrors = 0;
    checkLibraryVersion();
  } else if (libraryPollTimer) {
    clearTimeout(libraryPollTimer);
    libraryPollTimer = null;
  }
});
checkLibraryVersion();

async function loadHomeRecent() {
  if (homeLoaded) return;
  var container = document.getElementById('home-recent');
  if (!container) return;
  try {
    var data = await fetchRecords(1, 12, 'importacao', 0);
    var records = (data.records || []).slice(0, 6);
    container.innerHTML = records.length ? records.map(function(record) {
      var thumb = record.thumbnail_url
        ? '<img src="' + escapeHtml(record.thumbnail_url) + '" alt="" loading="lazy">'
        : '<div class="home-recent-placeholder">' + t('app.image') + '</div>';
      return '<button class="home-recent-card" type="button" data-go-tab="gallery">'
        + thumb + '<span>' + escapeHtml(record.arquivo || t('persons.unnamed')) + '</span></button>';
    }).join('') : '<p class="filter-empty">' + t('app.add_to_start') + '</p>';
    homeLoaded = true;
  } catch (error) {
    container.innerHTML = '<p class="filter-empty">' + t('app.recent_failed') + '</p>';
  }
}

// ── On this day ─────────────────────────────────────────────────────────
// One row per earlier year with photos taken on today's date; a photo opens
// the viewer over that year's photos. Nothing on this date hides the section.
var memoriesLoadedFor = null;

function localDateString(now) {
  var pad = function(n) { return String(n).padStart(2, '0'); };
  return now.getFullYear() + '-' + pad(now.getMonth() + 1) + '-' + pad(now.getDate());
}

// The days of that year remembered today, as the server counts them: a leap
// day comes back on the 28th in the years without one (core/features/memories.py).
function memoryDays(today, year) {
  var leap = function(y) { return new Date(y, 1, 29).getMonth() === 1; };
  var day = today.slice(4);
  var leapDayToo = day === '-02-28' && !leap(Number(today.slice(0, 4))) && leap(year);
  return { dateFrom: year + day, dateTo: year + (leapDayToo ? '-02-29' : day) };
}

async function loadHomeMemories() {
  var today = localDateString(new Date());
  if (memoriesLoadedFor === today) return;
  var section = document.getElementById('home-memories-section');
  var container = document.getElementById('home-memories');
  if (!section || !container) return;
  var data;
  try { data = await fetchOnThisDay(today); } catch (_) { return; }
  var years = (data.years || []).filter(function(year) { return (year.records || []).length; });
  memoriesLoadedFor = today;
  section.hidden = years.length === 0;
  container.innerHTML = years.map(function(year, y) {
    var label = tn('app.years_ago', year.years_ago);
    var cards = year.records.map(function(record, i) {
      var thumb = record.thumbnail_url
        ? '<img src="' + escapeHtml(record.thumbnail_url) + '" alt="" loading="lazy">'
        : '<div class="home-recent-placeholder">' + t('app.image') + '</div>';
      return '<button class="home-recent-card" type="button" data-memory-year="' + y + '" data-memory-pos="' + i + '"'
        + ' aria-label="' + escapeHtml(record.arquivo || t('app.photo')) + '">' + thumb + '</button>';
    }).join('');
    return '<div class="home-memory-year"><span>' + escapeHtml(label + ' · ' + year.year) + '</span>'
      + '<button class="btn-link" type="button" data-memory-all="' + year.year + '">'
      + escapeHtml(t('page.see_all') + ' (' + year.total + ')') + '</button></div>'
      + '<div class="home-recent-grid">' + cards + '</div>';
  }).join('');
  container.querySelectorAll('[data-memory-all]').forEach(function(button) {
    button.addEventListener('click', function() {
      window.dispatchEvent(new CustomEvent('iris:browse', { detail: memoryDays(today, Number(button.dataset.memoryAll)) }));
    });
  });
  container.querySelectorAll('[data-memory-year]').forEach(function(card) {
    card.addEventListener('click', function() {
      var year = years[Number(card.dataset.memoryYear)];
      openDetail(year.records, Number(card.dataset.memoryPos));
    });
  });
}

function openSearch(query) {
  switchTab('search');
  var input = document.getElementById('gallery-search');
  if (query) {
    input.value = query;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }
  input.focus();
}

// ── Custom events ─────────────────────────────────────────────────────────

// Something came back from the trash: cached pages show the old catalogue.
window.addEventListener('iris:library-changed', function() {
  invalidateCache();
  homeLoaded = false;
});

window.addEventListener('iris:similar', function(e) {
  // Set the gallery into search mode (runGallerySimilar flips searchActive
  // synchronously) before switching, so initGallery won't load page 1 over it.
  runGallerySimilar(e.detail.index, e.detail.db_id);
  switchTab('gallery');
});

window.addEventListener('iris:browse', function(e) {
  // A subject, an album or a day of an earlier year: the gallery through that
  // filter alone, without the search or the albums ticked for an earlier one.
  document.getElementById('gallery-search').value = '';
  document.querySelectorAll('.collection-filter:checked, .concept-filter:checked').forEach((box) => { box.checked = false; });
  browseOnly(e.detail);
  switchTab('gallery');
});

window.addEventListener('iris:album', function(e) {
  showAlbumNext(e.detail.id);
  switchTab('collections');
});

window.addEventListener('iris:person', function(e) {
  // Browse all media of a person in the gallery (same search-mode trick).
  runGalleryPerson(e.detail.personId);
  switchTab('gallery');
});

window.addEventListener('iris:face-search', function(e) {
  if (e.detail && e.detail.file) {
    runGalleryFaceSearch(e.detail.file);
    switchTab('gallery');
  }
});

window.addEventListener('iris:face', function(e) {
  // Search by a specific detected face (a gallery item used as reference).
  runGalleryFaceByFace(e.detail.faceId);
  switchTab('gallery');
});

window.addEventListener('iris:face-record', function(e) {
  runGalleryFaceByRecord(e.detail.index, e.detail.db_id);
  switchTab('gallery');
});

// ── Sidebar build ────────────────────────────────────────────────────────

// The filters ticked before the lists are drawn again stay ticked: the grid is
// still showing them.
function redrawFilterList(list, html) {
  var ticked = new Set([...list.querySelectorAll('input:checked')].map(function(el) { return el.value; }));
  list.innerHTML = html;
  list.querySelectorAll('input').forEach(function(el) { el.checked = ticked.has(el.value); });
}

// On the document, once: a box works from the moment it is drawn, not only
// after every list has arrived.
document.addEventListener('change', function(event) {
  if (event.target.matches?.('.collection-filter, .concept-filter')) invalidateCache();
});

async function buildSidebar() {
  try {
    var info = await fetchInfo();
    applyCapabilities(info.capabilities || {});
    reportInterfaceLanguage();
    // Shared spaces exist only between accounts of a private server.
    document.querySelectorAll('[data-requires-accounts]').forEach(function(element) {
      element.hidden = !info.multiuser;
    });
    document.getElementById('status-badge').innerHTML =
      '<i></i>' + info.total_records + ' itens';

    var colData = await listCollections();
    var colList = document.getElementById('collections-list');
    if (colData.collections && colData.collections.length) {
      redrawFilterList(colList, colData.collections.map(function(c) {
        return '<label class="filter-checkbox"><input type="checkbox" value="' + c.id + '" class="collection-filter"> ' + escapeHtml(c.name) + ' (' + (c.count || 0) + ')</label>';
      }).join(''));
    } else {
      colList.innerHTML = '<span class="filter-empty">' + t('app.no_albums') + '</span>';
    }

    var concData = await listConcepts();
    var concList = document.getElementById('concepts-list');
    if (concData.concepts && concData.concepts.length) {
      redrawFilterList(concList, concData.concepts.map(function(c) {
        return '<label class="filter-checkbox"><input type="checkbox" value="' + c.id + '" class="concept-filter"> ' + escapeHtml(c.name) + ' (' + (c.assoc_count || 0) + ')</label>';
      }).join(''));
    } else {
      concList.innerHTML = '<span class="filter-empty">' + t('app.nothing_taught') + '</span>';
    }
  } catch (err) {
    document.getElementById('status-badge').innerHTML = '<i></i>' + t('app.offline');
  }
}

// The account's annotations follow its interface language until it picks one
// in the settings: said once per browser and language (the server keeps a
// language the account chose).
function reportInterfaceLanguage() {
  var lang = window.irisI18n.lang;
  var key = 'iris-annotation-lang-reported';
  try {
    if (localStorage.getItem(key) === lang) return;
  } catch (_error) {
    return;
  }
  setAnnotationLanguage(lang, 'interface').then(function() {
    try { localStorage.setItem(key, lang); } catch (_error) { /* private mode */ }
  }).catch(function() { /* a language the translator does not write: stays as it was */ });
}

function applyCapabilities(capabilities) {
  window.__irisCapabilities = capabilities;
  var semanticSearch = capabilities.semantic_search !== false;
  var imageSearch = capabilities.image_search !== false;
  var similarSearch = capabilities.similar_search !== false;
  var faceSearch = capabilities.face_search !== false;

  document.querySelectorAll('[data-requires-semantic]').forEach(function(element) {
    element.hidden = !semanticSearch;
    element.disabled = !semanticSearch;
  });
  document.querySelectorAll('[data-requires-image]').forEach(function(element) {
    element.hidden = !imageSearch;
  });
  // Tile shortcuts that would find nothing without vectors/AI (cards already drawn too).
  document.body.classList.toggle('no-image-search', !imageSearch);
  document.body.classList.toggle('no-similar-search', !similarSearch);
  document.body.classList.toggle('no-face-search', !faceSearch);
  document.querySelectorAll('[data-requires-face]').forEach(function(element) {
    element.hidden = !faceSearch;
  });
  var searchInput = document.getElementById('gallery-search');
  if (searchInput) {
    searchInput.placeholder = semanticSearch
      ? t('app.search_placeholder_semantic')
      : t('app.search_placeholder_name');
  }
  // The query leaves the machine only for a model that reads English alone,
  // when the local translator cannot load and the instance allows it.
  var translateHelp = document.getElementById('search-translate-help');
  if (translateHelp) {
    translateHelp.dataset.i18n = capabilities.query_may_leave === true
      ? 'page.improves_results_in_portuguese_but'
      : 'search.translate_here';
    translateHelp.textContent = t(translateHelp.dataset.i18n);
  }
  var searchMode = document.getElementById('search-mode');
  var annotationsOnly = capabilities.annotation_synonyms === true && searchMode && searchMode.value === 'description';
  if (!semanticSearch && searchMode && !annotationsOnly) searchMode.value = 'quick';

  var webchatOption = document.querySelector('[data-webchat-option]');
  if (webchatOption) {
    var webchatAvailable = capabilities.webchat_enrichment !== false;
    webchatOption.hidden = !webchatAvailable;
    webchatOption.disabled = !webchatAvailable;
    var backend = document.getElementById('we-backend');
    if (!webchatAvailable && backend && backend.value === 'webchat') {
      backend.value = '';
      localStorage.setItem('irisEnrichBackend', JSON.stringify(getEnrichBackendConfig()));
      syncEnrichBackendFields();
    }
  }
}

// ── Floating selection panel ─────────────────────────────────────────────

window.addEventListener('iris:selection-changed', function() {
  var n = window.__irisSelection.size;
  var panel = document.getElementById('floating-panel');
  var summary = document.getElementById('selection-summary');
  var empty = document.getElementById('selection-empty');
  summary.style.display = n ? 'flex' : 'none';
  empty.style.display = n ? 'none' : 'block';
  document.getElementById('selection-count').textContent = n;
  if (n === 0) { panel.style.display = 'none'; return; }
  panel.style.display = 'flex';
  document.getElementById('floating-count').textContent = n + ' selecionado(s)';
  var indices = Array.from(window.__irisSelection.keys()).slice(0, 8);
  document.getElementById('floating-thumbs').innerHTML = indices.map(function(i) {
    var card = document.querySelector('.media-card[data-index="' + i + '"]');
    var img = card ? card.querySelector('img') : null;
    return img ? '<img src="' + img.src + '" alt="">' : '';
  }).join('');
});

// ── Trash selected ───────────────────────────────────────────────────────

async function resolveSelectedDbIds() {
  var dbIds = [];
  var missing = [];
  window.__irisSelection.forEach(function(value, index) {
    if (typeof value === 'number' && value > 0) {
      dbIds.push(value);
      return;
    }
    var card = document.querySelector('.media-card[data-index="' + index + '"]');
    var attr = card && card.dataset ? Number(card.dataset.dbId) : 0;
    if (attr > 0) {
      window.__irisSelection.set(index, attr);
      dbIds.push(attr);
    } else {
      missing.push(index);
    }
  });
  // Fallback only for cards rendered without data-db-id, bounded to 8 concurrent requests.
  for (var start = 0; start < missing.length; start += 8) {
    var batch = missing.slice(start, start + 8);
    var records = await Promise.all(batch.map(function(index) {
      return fetchRecord(index).catch(function() {
        throw new Error(t('app.item_not_found', { index: index }));
      });
    }));
    records.forEach(function(record) {
      if (record && record.db_id) dbIds.push(record.db_id);
    });
  }
  return dbIds;
}

var collectionModal = document.getElementById('collection-modal');
var collectionModalState = {
  collections: [],
  dbIds: [],
  busy: false,
};

function setCollectionModalStatus(message, type) {
  var status = document.getElementById('collection-modal-status');
  status.textContent = message || '';
  status.className = 'collection-modal-status' + (type ? ' ' + type : '');
}

function closeCollectionModal() {
  collectionModal.hidden = true;
  collectionModal.setAttribute('aria-hidden', 'true');
  collectionModalState.collections = [];
  collectionModalState.dbIds = [];
  collectionModalState.busy = false;
  document.getElementById('collection-modal-list').innerHTML = '';
  document.getElementById('collection-modal-name').value = '';
  setCollectionModalStatus('');
}

function renderCollectionChoices() {
  var list = document.getElementById('collection-modal-list');
  var collections = collectionModalState.collections;
  if (!collections.length) {
    list.innerHTML = '<p class="filter-empty">' + t('app.no_albums_create') + '</p>';
    return;
  }
  list.innerHTML = collections.map(function(collection) {
    return '<button class="collection-choice" type="button" data-collection-id="' + collection.id + '">'
      + '<strong>' + escapeHtml(collection.name) + '</strong>'
      + '<span>' + tn('common.items', collection.count || 0) + '</span>'
      + '</button>';
  }).join('');
}

async function openCollectionModal() {
  var selectedCount = window.__irisSelection.size;
  if (!selectedCount) return;
  collectionModal.hidden = false;
  collectionModal.setAttribute('aria-hidden', 'false');
  document.getElementById('collection-modal-count').textContent = selectedCount;
  document.getElementById('collection-modal-list').innerHTML = '<p class="filter-empty">' + t('app.loading_albums') + '</p>';
  setCollectionModalStatus(t('app.resolving'));
  try {
    collectionModalState.dbIds = await resolveSelectedDbIds();
    if (!collectionModalState.dbIds.length) {
      throw new Error(t('app.no_db_id'));
    }
    setCollectionModalStatus(t('app.choose_album'));
    var data = await listCollections();
    collectionModalState.collections = data.collections || [];
    renderCollectionChoices();
    document.getElementById('collection-modal-name').focus();
  } catch (err) {
    setCollectionModalStatus(t('common.error', { message: err.message }), 'error');
    toast(t('common.error', { message: err.message }), 'error');
  }
}

async function addSelectionToCollection(collectionId, collectionName) {
  if (collectionModalState.busy) return;
  collectionModalState.busy = true;
  setCollectionModalStatus(t('app.adding'));
  try {
    var result = await addCollectionMembers(collectionId, collectionModalState.dbIds);
    var added = typeof result.added === 'number' ? result.added : collectionModalState.dbIds.length;
    toast(tn('app.added_to_album', added, { name: collectionName }), 'success');
    window.__irisSelection.clear();
    window.dispatchEvent(new CustomEvent('iris:selection-changed'));
    closeCollectionModal();
    buildSidebar();
  } catch (err) {
    setCollectionModalStatus(t('common.error', { message: err.message }), 'error');
    toast(t('common.error', { message: err.message }), 'error');
    collectionModalState.busy = false;
  }
}

collectionModal.addEventListener('click', function(event) {
  if (event.target === collectionModal || event.target.id === 'collection-modal-close') {
    closeCollectionModal();
    return;
  }
  var choice = event.target.closest('.collection-choice');
  if (!choice) return;
  var collectionId = parseInt(choice.dataset.collectionId, 10);
  var collection = collectionModalState.collections.find(function(item) {
    return item.id === collectionId;
  });
  if (!collection) return;
  addSelectionToCollection(collection.id, collection.name);
});

document.getElementById('collection-modal-create-form').addEventListener('submit', async function(event) {
  event.preventDefault();
  if (collectionModalState.busy) return;
  var input = document.getElementById('collection-modal-name');
  var name = input.value.trim();
  if (!name) {
    setCollectionModalStatus(t('app.album_name_required'), 'error');
    input.focus();
    return;
  }
  collectionModalState.busy = true;
  setCollectionModalStatus(t('app.creating_album'));
  try {
    var created = await createCollection(name);
    var collectionId = created.collection_id;
    if (!collectionId) {
      var data = await listCollections();
      var normalized = name.toLowerCase();
      var match = (data.collections || []).find(function(collection) {
        return String(collection.name || '').toLowerCase() === normalized;
      });
      collectionId = match ? match.id : null;
    }
    if (!collectionId) throw new Error(t('app.album_no_id'));
    collectionModalState.busy = false;
    await addSelectionToCollection(collectionId, name);
  } catch (err) {
    setCollectionModalStatus(albumNameError(err, name), 'error');
    toast(albumNameError(err, name), 'error');
    collectionModalState.busy = false;
  }
});

document.getElementById('btn-trash-selected').addEventListener('click', async function() {
  var count = window.__irisSelection.size;
  if (!count) return;
  var days = 30;
  try { days = (await listTrash({ limit: 1 })).trash_days; } catch (err) { /* keep the default */ }
  var okTrash = await confirmModal(
    tn('app.trash_confirm', count, { days: days }),
    { kicker: t('app.selection'), title: t('detail.trash_title'), confirmLabel: t('review.move'), danger: true });
  if (!okTrash) return;
  try {
    var ids = await resolveSelectedDbIds();
    var result = await trashRecords(ids);
    toast(tn('app.trashed', result.moved)
      + (result.failed ? ' ' + tn('app.trash_failed', result.failed) : ''),
      result.failed ? 'error' : 'success');
    window.__irisSelection.clear();
    window.dispatchEvent(new CustomEvent('iris:selection-changed'));
    window.location.reload();
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
  }
});

function finishPersonEdit() {
  window.__irisSelection.clear();
  window.dispatchEvent(new CustomEvent('iris:selection-changed'));
  var view = window.__irisPersonView;
  if (view) runGalleryPerson(view.id);
}

// Mark who appears in the selected media, also where no face was detected.
document.getElementById('btn-person-selected').addEventListener('click', async function() {
  if (!window.__irisSelection.size) return;
  try {
    var personId = await choosePersonToMark(t('app.who_in_these'));
    if (personId == null) return;
    var ids = await resolveSelectedDbIds();
    var result = await addPersonMedia(personId, ids);
    toast(result.count ? tn('app.marked', result.count)
      : t('app.already_marked'), 'success');
    finishPersonEdit();
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
  }
});

// Viewing a person: take wrongly grouped media away, and teach the grouping.
var notPersonButton = document.getElementById('btn-not-person-selected');
window.addEventListener('iris:person-view', function(event) {
  var person = event.detail;
  notPersonButton.hidden = !person;
  if (person) notPersonButton.textContent = t('app.not_person', { name: person.name || t('app.this_person') });
});
notPersonButton.addEventListener('click', async function() {
  var view = window.__irisPersonView;
  var count = window.__irisSelection.size;
  if (!view || !count) return;
  var ok = await confirmModal(
    tn('app.not_person_confirm', count, { name: view.name || t('app.this_person') }),
    { kicker: t('persons.kicker'), title: t('app.not_person_title', { name: view.name || t('app.this_person') }), confirmLabel: t('common.remove') });
  if (!ok) return;
  try {
    var ids = await resolveSelectedDbIds();
    var result = await removePersonMedia(view.id, ids);
    toast(tn('app.removed_from_person', result.count), 'success');
    finishPersonEdit();
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
  }
});

document.getElementById('btn-collection-selected').addEventListener('click', async function() {
  openCollectionModal();
});

document.getElementById('btn-space-selected').addEventListener('click', async function() {
  if (!window.__irisSelection.size) return;
  try {
    var ids = await resolveSelectedDbIds();
    if (await chooseSpaceFor(ids)) {
      window.__irisSelection.clear();
      window.dispatchEvent(new CustomEvent('iris:selection-changed'));
    }
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
  }
});

document.getElementById('btn-enrich-selected').addEventListener('click', async function() {
  if (!window.__irisSelection.size) return;
  try {
    var ids = await resolveSelectedDbIds();
    await runWebEnrichment(ids, false, false);
  } catch (err) {
    showWebEnrichmentPanel();
    document.getElementById('web-enrichment-status').textContent = t('common.error', { message: err.message });
    toast(t('common.error', { message: err.message }), 'error');
  }
});

function getEnrichBackendConfig() {
  var temp = document.getElementById('we-temporary');
  return {
    backend: (document.getElementById('we-backend') || {}).value || '',
    model: (document.getElementById('we-model') || {}).value || '',
    temporary: temp ? temp.checked : true,
  };
}

function syncEnrichBackendFields() {
  var backend = (document.getElementById('we-backend') || {}).value || '';
  var show = function(id, on) {
    var el = document.getElementById(id);
    if (el) el.hidden = !on;
  };
  show('we-model-wrap', backend === 'openai' || backend === 'gemini');
  show('we-temporary-wrap', backend === 'webchat');
}

function restoreEnrichBackendConfig() {
  try {
    var saved = JSON.parse(localStorage.getItem('irisEnrichBackend') || '{}');
    ['backend', 'model'].forEach(function(k) {
      var el = document.getElementById('we-' + k);
      if (el && saved[k] != null) el.value = saved[k];
    });
    var temp = document.getElementById('we-temporary');
    if (temp && saved.temporary != null) temp.checked = !!saved.temporary;
  } catch (e) { /* ignore */ }
  syncEnrichBackendFields();
}

['we-backend', 'we-model', 'we-temporary'].forEach(function(id) {
  var el = document.getElementById(id);
  if (!el) return;
  el.addEventListener('change', function() {
    syncEnrichBackendFields();
    localStorage.setItem('irisEnrichBackend', JSON.stringify(getEnrichBackendConfig()));
  });
});
restoreEnrichBackendConfig();

function backendLabel() {
  var b = (document.getElementById('we-backend') || {}).value || '';
  return t({ '': 'enrich.backend_heuristic', openai: 'enrich.backend_openai', gemini: 'enrich.backend_gemini',
           webchat: 'enrich.backend_webchat' }[b] || 'enrich.backend_ai');
}

// force: ignora o cache; research: refaz a busca no Lens (false = reaproveita fontes).
async function runWebEnrichment(ids, force, research) {
  window.__irisLastEnrichIds = ids;
  var job = await createEnrichmentJob(ids, force, getEnrichBackendConfig(), research);
  showWebEnrichmentPanel();
  if (!force && job.cached > 0) {
    toast(t('enrich.cached', { cached: job.cached, total: job.total }), 'info');
  } else if (research) {
    toast(tn('enrich.researching', job.total), 'success');
  } else if (force) {
    toast(tn('enrich.resending', job.total, { backend: backendLabel() }), 'success');
  } else {
    toast(tn('enrich.started', job.total), 'success');
  }
  // Once there are results, both re-run actions make sense.
  var hasRun = force || job.total > 0;
  document.getElementById('web-enrichment-redistill').hidden = !hasRun;
  document.getElementById('web-enrichment-research').hidden = !hasRun;
  pollWebEnrichmentJob(job.job_id);
}

function showWebEnrichmentPanel() {
  var panel = document.getElementById('web-enrichment-panel');
  panel.hidden = false;
  loadWebEnrichmentSuggestions();
}

// Reaproveita as fontes já encontradas e só re-roda a IA (sem nova busca no Lens).
document.getElementById('web-enrichment-redistill').addEventListener('click', async function() {
  var ids = window.__irisLastEnrichIds || [];
  if (!ids.length) return;
  var okRedistill = await confirmModal(
    t('enrich.redistill_confirm', { count: ids.length, backend: backendLabel() }),
    { kicker: t('enrich.kicker'), title: t('enrich.redistill_title'), confirmLabel: t('enrich.resend') });
  if (!okRedistill) return;
  runWebEnrichment(ids, true, false).catch(function(err) {
    toast(t('common.error', { message: err.message }), 'error');
  });
});

// Refaz a busca no Lens do zero (pode abrir o navegador, demorar e pedir CAPTCHA).
document.getElementById('web-enrichment-research').addEventListener('click', async function() {
  var ids = window.__irisLastEnrichIds || [];
  if (!ids.length) return;
  var okResearch = await confirmModal(
    t('enrich.research_confirm', { count: ids.length }),
    { kicker: t('enrich.kicker'), title: t('enrich.research_title'), confirmLabel: t('enrich.research') });
  if (!okResearch) return;
  runWebEnrichment(ids, true, true).catch(function(err) {
    toast(t('common.error', { message: err.message }), 'error');
  });
});

document.getElementById('web-enrichment-close').addEventListener('click', function() {
  document.getElementById('web-enrichment-panel').hidden = true;
  stopWePolling();
});

// Live status: keeps a per-step elapsed counter ticking every second (the
// browser is hidden, so a long step must still *look* alive and not errored).
var __weTick = null;
var __wePollTimer = null;
var __wePollRun = 0;
var __weActiveJobId = null;
var __wePollErrors = 0;
var __weLastSuggestionsKey = '';
var __weJob = null;
var __weStepStart = 0;
var __weLastMsg = '';

function renderWeStatus() {
  var el = document.getElementById('web-enrichment-status');
  var job = __weJob;
  if (!el || !job) return;
  el.classList.remove('we-error');
  if (job.status === 'failed') {
    el.classList.add('we-error');
    el.textContent = '✖ ' + t('enrich.failed', { message: job.error_message || job.message || t('enrich.unknown_error') });
    return;
  }
  if (job.status === 'completed') {
    el.textContent = '✓ ' + t('enrich.done', { done: job.done, total: job.total });
    return;
  }
  var secs = Math.round((Date.now() - __weStepStart) / 1000);
  var dots = '.'.repeat((Math.floor(Date.now() / 500) % 3) + 1);
  var line = '⏳ ' + (job.message || job.status) + dots
    + ' · ' + job.done + '/' + job.total + ' · ' + secs + 's';
  if (secs >= 20) {
    line += ' — ' + t('enrich.check_browser');
  }
  el.textContent = line;
}

function stopWeHeartbeat() {
  if (__weTick) { clearInterval(__weTick); __weTick = null; }
}

function stopWePolling() {
  __wePollRun += 1;
  __weActiveJobId = null;
  __wePollErrors = 0;
  if (__wePollTimer) { clearTimeout(__wePollTimer); __wePollTimer = null; }
  stopWeHeartbeat();
}

document.addEventListener('visibilitychange', function() {
  if (document.visibilityState === 'visible' && __weActiveJobId && !document.getElementById('web-enrichment-panel')?.hidden) {
    pollWebEnrichmentJob(__weActiveJobId, __wePollRun);
  } else if (document.visibilityState !== 'visible' && __wePollTimer) {
    clearTimeout(__wePollTimer);
    __wePollTimer = null;
  }
});

async function pollWebEnrichmentJob(jobId, runId) {
  var isNewJob = runId === undefined;
  if (isNewJob) {
    stopWePolling();
    runId = __wePollRun;
    __weActiveJobId = jobId;
    __weLastSuggestionsKey = '';
  }
  if (runId !== __wePollRun) return;
  if (document.getElementById('web-enrichment-panel')?.hidden) {
    stopWePolling();
    return;
  }
  if (document.visibilityState !== 'visible') return;
  if (__wePollTimer) { clearTimeout(__wePollTimer); __wePollTimer = null; }
  if (!__weTick) {
    __weStepStart = Date.now();
    __weLastMsg = '';
    __weTick = setInterval(renderWeStatus, 500);  // ticks even between polls
  }
  try {
    var job = await getEnrichmentJob(jobId);
    if (runId !== __wePollRun) return;
    __wePollErrors = 0;
    if (job.message !== __weLastMsg || (job.done || 0) !== ((__weJob || {}).done || 0)) {
      __weStepStart = Date.now();  // a new step started -> reset the step timer
      __weLastMsg = job.message;
    }
    __weJob = job;
    renderWeStatus();
    var suggestionsKey = job.status + ':' + (job.done || 0);
    if (suggestionsKey !== __weLastSuggestionsKey) {
      __weLastSuggestionsKey = suggestionsKey;
      await loadWebEnrichmentSuggestions();
      if (runId !== __wePollRun) return;
    }
    if (job.status === 'queued' || job.status === 'running') {
      __wePollTimer = setTimeout(function() { pollWebEnrichmentJob(jobId, runId); }, 1400);
    } else {
      stopWePolling();
      if (job.status === 'completed') {
        toast(t('enrich.completed'), 'success');
      } else if (job.status === 'failed') {
        toast(t('enrich.job_failed', { message: job.error_message || job.message }), 'error');
      }
    }
  } catch (err) {
    if (runId !== __wePollRun) return;
    var el = document.getElementById('web-enrichment-status');
    if (el) el.textContent = '⚠ ' + t('enrich.no_answer', { message: err.message });
    var permanent = /\bAPI 4\d\d\b/.test(err.message || '');
    __wePollErrors += 1;
    if (permanent || __wePollErrors >= 8) {
      stopWePolling();
      return;
    }
    stopWeHeartbeat();
    var delay = Math.min(30000, 2500 * Math.pow(2, __wePollErrors - 1));
    __wePollTimer = setTimeout(function() { pollWebEnrichmentJob(jobId, runId); }, delay);
  }
}

async function loadWebEnrichmentSuggestions() {
  var list = document.getElementById('web-enrichment-list');
  try {
    var data = await listEnrichmentSuggestions('pending');
    var suggestions = data.suggestions || [];
    if (!suggestions.length) {
      list.innerHTML = '<p class="filter-empty">' + t('enrich.none_pending') + '</p>';
      return;
    }
    list.innerHTML = suggestions.map(renderWebEnrichmentSuggestion).join('');
  } catch (err) {
    list.innerHTML = '<p style="color:var(--accent);">' + escapeHtml(t('common.error', { message: err.message })) + '</p>';
  }
}

function renderWebEnrichmentSuggestion(item) {
  var sources = (item.sources || []).slice(0, 5).map(function(source) {
    var href = source.source_url || source.url;
    var label = source.title || source.domain || href;
    var sourceLabel = href
      ? '<a href="' + escapeHtml(href) + '" target="_blank" rel="noopener">' + escapeHtml(label || t('enrich.source')) + '</a>'
      : '<span>' + escapeHtml(label || t('enrich.source_no_link')) + '</span>';
    return '<li>' + sourceLabel
      + (source.domain ? ' <span>' + escapeHtml(source.domain) + '</span>' : '')
      + '</li>';
  }).join('');
  var fields = [
    ['character', t('enrich.field_character'), item.character],
    ['source_work', t('enrich.field_work'), item.source_work],
    ['style', t('enrich.field_style'), item.style],
    ['meme_archetype', t('enrich.field_archetype'), item.meme_archetype],
    ['context', t('enrich.field_context'), item.context],
    ['tags', t('enrich.field_tags'), item.tags],
    ['summary', t('enrich.field_summary'), item.summary],
  ].map(function(field) {
    var hasValue = field[2] && String(field[2]).trim();
    return '<label class="web-field' + (hasValue ? '' : ' muted') + '">'
      + '<input type="checkbox" data-field="' + field[0] + '"' + (hasValue ? ' checked' : ' disabled') + '>'
      + '<span><strong>' + field[1] + '</strong>' + escapeHtml(field[2] || t('enrich.no_suggestion')) + '</span>'
      + '</label>';
  }).join('');
  var warn = item.error_message
    ? '<p class="web-warn">⚠ ' + escapeHtml(item.error_message) + '</p>'
    : '';
  return '<article class="web-suggestion-card" data-suggestion-id="' + item.id + '">'
    + '<div class="web-suggestion-main">'
    + '<h4>' + escapeHtml(item.arquivo || t('enrich.record', { id: item.meme_id })) + '</h4>'
    + warn
    + '<p>' + escapeHtml(item.summary || t('enrich.no_summary')) + '</p>'
    + '<span class="score-badge">' + t('enrich.confidence', { value: Number(item.confidence || 0).toFixed(2) }) + '</span>'
    + '</div>'
    + '<div class="web-fields">' + fields + '</div>'
    + '<details class="web-sources"><summary>' + t('enrich.sources', { count: (item.sources || []).length }) + '</summary><ul>' + sources + '</ul></details>'
    + '<div class="web-actions">'
    + '<button class="btn btn-primary" data-action="apply-web-suggestion">' + t('enrich.apply') + '</button>'
    + '<button class="btn btn-subtle" data-action="reject-web-suggestion">' + t('enrich.reject') + '</button>'
    + '</div>'
    + '</article>';
}

document.addEventListener('click', async function(event) {
  var applyButton = event.target.closest('button[data-action="apply-web-suggestion"]');
  var rejectButton = event.target.closest('button[data-action="reject-web-suggestion"]');
  var button = applyButton || rejectButton;
  if (!button) return;
  var card = button.closest('.web-suggestion-card');
  if (!card) return;
  var id = parseInt(card.dataset.suggestionId);
  button.disabled = true;
  try {
    if (applyButton) {
      var fields = Array.from(card.querySelectorAll('input[data-field]:checked')).map(function(input) {
        return input.dataset.field;
      });
      await applyEnrichmentSuggestion(id, fields);
      toast(t('enrich.applied'), 'success');
      invalidateCache();
      buildSidebar();
    } else {
      await rejectEnrichmentSuggestion(id);
      toast(t('enrich.rejected'), 'info');
    }
    await loadWebEnrichmentSuggestions();
  } catch (err) {
    toast(t('common.error', { message: err.message }), 'error');
  } finally {
    button.disabled = false;
  }
});

// ── Search controls ─────────────────────────────────────────────────────

var searchScopes = {
  precise: { threshold: 0.30, topK: 30, help: 'search.scope_precise' },
  balanced: { threshold: 0.15, topK: 50, help: 'search.scope_balanced' },
  broad: { threshold: -0.05, topK: 100, help: 'search.scope_broad' },
};

document.getElementById('search-scope').addEventListener('change', function() {
  var preset = searchScopes[this.value] || searchScopes.balanced;
  document.getElementById('search-threshold').value = preset.threshold;
  document.getElementById('search-topk').value = preset.topK;
  document.getElementById('search-scope-help').textContent = t(preset.help);
});

document.getElementById('btn-surprise').addEventListener('click', function() {
  runGalleryRandom(parseInt(document.getElementById('search-topk').value) || 50);
  switchTab('gallery');
});

document.getElementById('btn-refresh').addEventListener('click', function() {
  invalidateCache();
  window.dispatchEvent(new CustomEvent('iris:selection-changed'));
  toast(t('app.data_refreshed'), 'info');
});

var sidebarToggle = document.getElementById('sidebar-toggle');
var sidebarScrim = document.getElementById('sidebar-scrim');

function setSidebarOpen(open) {
  document.body.classList.toggle('sidebar-open', open);
  sidebarToggle.setAttribute('aria-expanded', String(open));
}

sidebarToggle.addEventListener('click', function() {
  setSidebarOpen(!document.body.classList.contains('sidebar-open'));
});

sidebarScrim.addEventListener('click', function() {
  setSidebarOpen(false);
});

document.addEventListener('keydown', function(event) {
  if (event.key !== 'Escape') return;
  if (!collectionModal.hidden) {
    closeCollectionModal();
    return;
  }
  if (lightbox.classList.contains('open')) {
    closeImageLightbox();
    return;
  }
  setSidebarOpen(false);
});

// ── Video volume sync ───────────────────────────────────────────────────

var _videoVolume = 0.3;
document.addEventListener('volumechange', function(e) {
  if (e.target.matches('video')) {
    _videoVolume = e.target.volume;
    document.querySelectorAll('video').forEach(function(v) {
      if (v !== e.target) v.volume = _videoVolume;
    });
  }
}, true);

// Set initial volume for any video that starts playing
document.addEventListener('play', function(e) {
  if (e.target.matches('video') && e.target.volume !== _videoVolume) {
    e.target.volume = _videoVolume;
  }
}, true);

// ── Statistics (extension chart) ──────────────────────────────────────────

window.__showStats = async function() {
  var el = document.getElementById('stats-container');
  if (el.style.display === 'block') { el.style.display = 'none'; return; }
  el.style.display = 'block';
  el.innerHTML = '<p style="color:var(--text-muted);">' + t('common.loading') + '</p>';
  try {
    // Stats panel is the one place that wants the missing-file count, so it
    // opts into the O(N) scan; the sidebar's fetchInfo() stays syscall-free.
    var info = await fetchInfo({ checkMissing: true });
    var counts = info.extension_counts || {};
    var sorted = Object.entries(counts).sort(function(a, b) { return b[1] - a[1]; });
    var maxCount = sorted.length ? sorted[0][1] : 1;
    var html = '<p style="font-size:11px;margin-bottom:4px;">' + t('app.extensions', { count: tn('common.items', info.total_records) }) + '</p>';
    if (info.missing_count) {
      html += '<p class="danger-text" style="font-size:10px;margin-bottom:6px;">'
        + tn('app.missing_files', info.missing_count) + '</p>';
    }
    sorted.slice(0, 15).forEach(function(e) {
      var pct = Math.round(e[1] / maxCount * 100);
      html += '<div style="font-size:10px;margin:2px 0;">'
        + '<span style="display:inline-block;width:50px;">' + e[0] + '</span>'
        + '<span style="display:inline-block;background:var(--accent);height:10px;border-radius:2px;width:' + pct + '%;min-width:2px;"></span> '
        + '<span>' + e[1] + '</span></div>';
    });
    el.innerHTML = html;
  } catch(e) { el.innerHTML = '<p style="color:var(--accent);">' + t('app.error') + '</p>'; }
};

// ── Init ─────────────────────────────────────────────────────────────────

(function init() {
  var accountButton = document.getElementById('account-button');
  fetch('/api/auth/me').then(function(response) {
    if (!response.ok) return null;
    return response.json();
  }).then(function(user) {
    announceUpdate(user);
    if (!user || !accountButton) return;
    accountButton.hidden = false;
    accountButton.textContent = user.display_name || user.username;
    accountButton.title = t('app.your_account');
    accountButton.setAttribute('aria-haspopup', 'menu');
    accountButton.setAttribute('aria-expanded', 'false');
    // A click on the name used to sign out at once, which read as a broken
    // button; it now opens a menu that says who is signed in and offers "Sair".
    var menu = document.createElement('div');
    menu.className = 'account-menu';
    menu.setAttribute('role', 'menu');
    menu.hidden = true;
    var who = document.createElement('p');
    who.className = 'account-menu-who';
    who.textContent = t('app.signed_in_as', { name: user.username });
    var logout = document.createElement('button');
    logout.type = 'button';
    logout.className = 'btn btn-subtle';
    logout.setAttribute('role', 'menuitem');
    logout.textContent = t('devices.sign_out');
    logout.addEventListener('click', function() {
      fetch('/api/auth/logout', { method: 'POST' }).finally(function() { window.location.assign('/login'); });
    });
    menu.append(who, logout);
    accountButton.insertAdjacentElement('afterend', menu);
    function setMenu(open) {
      if (open) {
        // Fixed under the button, so the header's layout does not move it.
        var box = accountButton.getBoundingClientRect();
        menu.style.top = (box.bottom + 6) + 'px';
        menu.style.right = Math.max(8, window.innerWidth - box.right) + 'px';
      }
      menu.hidden = !open;
      accountButton.setAttribute('aria-expanded', String(open));
    }
    accountButton.addEventListener('click', function(event) {
      event.stopPropagation();
      setMenu(menu.hidden);
    });
    document.addEventListener('click', function(event) {
      if (!menu.hidden && !menu.contains(event.target)) setMenu(false);
    });
    document.addEventListener('keydown', function(event) {
      if (event.key === 'Escape' && !menu.hidden) setMenu(false);
    });
  }).catch(function() {});
  document.querySelectorAll('[data-primary-tab]').forEach(function(btn) {
    btn.addEventListener('click', function() { switchTab(btn.dataset.primaryTab); });
  });
  bindMoreMenu();
  var experienceSelect = document.getElementById('ui-experience');
  var experienceHelp = document.getElementById('ui-experience-help');
  function syncExperienceControls() {
    var experience = window.getIrisExperience ? window.getIrisExperience() : 'photos';
    if (experienceSelect) experienceSelect.value = experience;
    if (experienceHelp) {
      experienceHelp.textContent = experience === 'workspace'
        ? t('app.experience_workspace')
        : t('app.experience_photos');
    }
    var controls = document.getElementById('gallery-controls-disclosure');
    if (controls) controls.open = experience === 'workspace';
  }
  if (experienceSelect) {
    experienceSelect.addEventListener('change', function() {
      if (window.setIrisExperience) window.setIrisExperience(experienceSelect.value);
      syncExperienceControls();
    });
  }
  window.addEventListener('iris:experience-changed', syncExperienceControls);
  syncExperienceControls();
  var languageSelect = document.getElementById('ui-language');
  if (languageSelect) {
    // Each language is named in itself, so it is recognisable from any other.
    window.irisI18n.supported.forEach(function(code) {
      var option = document.createElement('option');
      option.value = code;
      option.textContent = (window.IRIS_STRINGS[code] || {})['lang.name'] || code;
      languageSelect.appendChild(option);
    });
    languageSelect.value = window.irisI18n.lang;
    languageSelect.addEventListener('change', function() { window.irisI18n.setLanguage(languageSelect.value); });
  }
  document.addEventListener('click', function(event) {
    var destination = event.target.closest('[data-go-tab]');
    if (!destination) return;
    switchTab(destination.dataset.goTab);
    var target = destination.dataset.goTarget && document.getElementById(destination.dataset.goTarget);
    if (target) revealWhileLoading(target);
  });
  warmSearchOnFocus(document.getElementById('home-search-input'));
  document.getElementById('home-search-form').addEventListener('submit', function(event) {
    event.preventDefault();
    openSearch(document.getElementById('home-search-input').value.trim());
  });
  document.getElementById('home-image-search').addEventListener('click', function() {
    switchTab('search');
    document.getElementById('gallery-image-search').click();
  });
  window.addEventListener('hashchange', function() {
    if (pendingHash && window.location.hash === pendingHash) {
      pendingHash = null;
      return;
    }
    pendingHash = null;
    switchTab(window.location.hash.slice(1) || 'home');
  });
  buildSidebar();
  var defaultTab = window.getIrisExperience && window.getIrisExperience() === 'photos'
    ? 'gallery'
    : 'home';
  switchTab(window.location.hash.slice(1) || defaultTab);
})();

// ── Drop files to upload ────────────────────────────────────────────────
// Files dragged from the computer onto the page are sent to the library; the
// image search box keeps its own drop (search by image) and marks it handled.
(function() {
  var depth = 0;
  function carriesFiles(event) {
    return Array.from((event.dataTransfer && event.dataTransfer.types) || []).indexOf('Files') >= 0;
  }
  document.addEventListener('dragenter', function(event) {
    if (!carriesFiles(event)) return;
    depth += 1;
    document.body.classList.add('drop-upload');
  });
  document.addEventListener('dragleave', function(event) {
    if (!carriesFiles(event)) return;
    depth = Math.max(0, depth - 1);
    if (!depth) document.body.classList.remove('drop-upload');
  });
  document.addEventListener('dragover', function(event) {
    if (carriesFiles(event)) event.preventDefault();
  });
  document.addEventListener('drop', async function(event) {
    depth = 0;
    document.body.classList.remove('drop-upload');
    if (event.defaultPrevented || !carriesFiles(event)) return;
    event.preventDefault();
    var files = Array.from(event.dataTransfer.files || []);
    switchTab('system');
    revealWhileLoading(document.getElementById('import-section'));
    if (!(await uploadDroppedFiles(files))) {
      toast(t('app.import_from_folder'), 'info');
    }
  });
})();
