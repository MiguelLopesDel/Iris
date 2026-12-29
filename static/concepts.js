/* ── Iris Concepts module ───────────────────────────────────────────────────
   Wizard (simplified): create, edit, auto-match, manage references, delete. */

import {
  addConceptReferences,
  confirmConceptMedia,
  createConceptWithReferences,
  deleteConcept,
  deleteConceptReference,
  escapeHtml,
  findConceptMatches,
  getConceptAssociations,
  getConceptReferences,
  listConcepts,
  rejectConceptMedia,
  updateConcept,
  mediaUrl,
} from './api.js?v=75';
import { confirmModal, toast } from './ui.js?v=20';
const { t, tn } = window.irisI18n;

var wizardStep = 0;
var wizardData = {};
var conceptsById = new Map();
var associationPages = new Map();
var recognitionLevels = [
  { value: 0.75, label: 'concepts.level_careful' },
  { value: 0.65, label: 'concepts.level_balanced' },
  { value: 0.55, label: 'concepts.level_broad' },
];

// The stored category stays in Portuguese (it is data); only its label is translated.
function categoryLabel(category) {
  var key = 'concepts.category_' + category;
  return window.IRIS_STRINGS.pt[key] !== undefined ? t(key) : category;
}

function recognitionLevelOptions(threshold) {
  var closest = recognitionLevels.reduce(function(best, level) {
    return Math.abs(level.value - threshold) < Math.abs(best.value - threshold) ? level : best;
  }, recognitionLevels[1]);
  return recognitionLevels.map(function(level) {
    return '<option value="' + level.value + '"' + (level === closest ? ' selected' : '') + '>'
      + t(level.label) + '</option>';
  }).join('');
}

function recognitionLevelLabel(threshold) {
  return t(recognitionLevels.reduce(function(best, level) {
    return Math.abs(level.value - threshold) < Math.abs(best.value - threshold) ? level : best;
  }, recognitionLevels[1]).label);
}

export function initConcepts() {
  loadConcepts();
  document.getElementById('btn-new-concept').onclick = startWizard;
}

// ── Wizard ─────────────────────────────────────────────────────────────────

function startWizard() {
  wizardStep = 1;
  wizardData = {
    name: '',
    category: 'outro',
    description: '',
    search_terms: '',
    auto_threshold: 0.65,
    refs: [],
  };
  renderWizard();
}

function renderWizard() {
  var wiz = document.getElementById('concept-wizard');
  wiz.style.display = 'block';
  if (wizardStep === 1) renderWizardStep1(wiz);
  else if (wizardStep === 2) renderWizardStep2(wiz);
  else if (wizardStep === 3) renderWizardStep3(wiz);
  else if (wizardStep === 4) renderWizardStep4(wiz);
}

function renderWizardStep1(wiz) {
  wiz.innerHTML = '<h4>' + t('concepts.step1') + '</h4>'
    + '<input type="text" id="wiz-name" placeholder="' + t('concepts.name_placeholder') + '" value="' + escapeHtml(wizardData.name) + '" style="width:100%;margin-bottom:8px;">'
    + '<label for="wiz-category">' + t('concepts.kind') + '</label>'
    + '<select id="wiz-category" style="width:100%;margin-bottom:8px;">'
    + ['pessoa','lugar','objeto','personagem','obra','arquetipo','animal','outro'].map(function(c) { return '<option value="' + c + '"' + (wizardData.category === c ? ' selected' : '') + '>' + escapeHtml(categoryLabel(c)) + '</option>'; }).join('')
    + '</select>'
    + '<button class="btn" onclick="document.getElementById(\'concept-wizard\').style.display=\'none\'">' + t('common.cancel') + '</button> '
    + '<button class="btn" style="background:var(--accent);color:#fff;" onclick="window.__wizNext()">' + t('common.continue') + '</button>';
}

window.__wizNext = function() {
  wizardData.name = document.getElementById('wiz-name').value.trim();
  wizardData.category = document.getElementById('wiz-category').value;
  if (!wizardData.name) { toast(t('concepts.name_required'), 'error'); return; }
  wizardStep = 2;
  renderWizard();
};

function renderWizardStep2(wiz) {
  var questions = wizardQuestions(wizardData.category);
  wiz.innerHTML = '<h4>' + t('concepts.step2') + '</h4>'
    + questions.map(function(question, index) {
      return '<label>' + escapeHtml(question) + '</label>'
        + '<input type="text" class="wiz-answer" data-question="' + index + '" value="'
        + escapeHtml((wizardData.answers || [])[index] || '') + '">';
    }).join('')
    + '<label>' + t('concepts.extra_terms') + '</label><input type="text" id="wiz-terms" value="' + escapeHtml(wizardData.search_terms) + '" placeholder="' + t('concepts.extra_terms_placeholder') + '">'
    + '<label for="wiz-threshold">' + t('concepts.precision') + '</label>'
    + '<select id="wiz-threshold">' + recognitionLevelOptions(wizardData.auto_threshold) + '</select>'
    + '<div style="margin-top:8px;">'
    + '<button class="btn" onclick="window.__wizBack()">' + t('concepts.back') + '</button> '
    + '<button class="btn btn-primary" onclick="window.__wizContextNext()">' + t('common.continue') + '</button></div>';
}

function wizardQuestions(category) {
  var map = {
    pessoa: [t('concepts.q_pessoa_1'), t('concepts.q_pessoa_2')],
    lugar: [t('concepts.q_lugar_1'), t('concepts.q_lugar_2')],
    personagem: [t('concepts.q_personagem_1'), t('concepts.q_personagem_2')],
    obra: [t('concepts.q_obra_1'), t('concepts.q_obra_2')],
    arquetipo: [t('concepts.q_arquetipo_1'), t('concepts.q_arquetipo_2')],
    objeto: [t('concepts.q_objeto_1'), t('concepts.q_objeto_2')],
    animal: [t('concepts.q_animal_1'), t('concepts.q_animal_2')],
    outro: [t('concepts.q_outro_1'), t('concepts.q_outro_2')],
  };
  return map[category] || map.outro;
}

window.__wizContextNext = function() {
  wizardData.answers = Array.from(document.querySelectorAll('.wiz-answer')).map(input => input.value.trim());
  wizardData.description = wizardData.answers.filter(Boolean).join(' ');
  wizardData.search_terms = document.getElementById('wiz-terms').value.trim();
  wizardData.auto_threshold = parseFloat(document.getElementById('wiz-threshold').value);
  wizardStep = 3;
  renderWizard();
};

function renderWizardStep3(wiz) {
  wiz.innerHTML = '<h4>' + t('concepts.step3') + '</h4>'
    + '<p style="font-size:11px;color:var(--text-muted);">' + t('concepts.step3_hint') + '</p>'
    + '<input type="file" id="wiz-refs" accept="image/*" multiple style="margin-bottom:8px;">'
    + '<div id="wiz-refs-preview" style="display:flex;gap:4px;flex-wrap:wrap;"></div>'
    + '<div style="margin-top:8px;">'
    + '<button class="btn" onclick="window.__wizBack()">' + t('concepts.back') + '</button> '
    + '<button class="btn btn-primary" onclick="window.__wizRefsNext()">' + t('common.continue') + '</button></div>';
  var fileInput = document.getElementById('wiz-refs');
  if (fileInput) fileInput.onchange = function() {
    wizardData.refs = Array.from(this.files);
    var preview = document.getElementById('wiz-refs-preview');
    preview.innerHTML = '';
    wizardData.refs.forEach(function(f) {
      var reader = new FileReader();
      reader.onload = function(e) {
        preview.innerHTML += '<img src="' + e.target.result + '" style="width:60px;height:60px;object-fit:cover;border-radius:4px;">';
      };
      reader.readAsDataURL(f);
    });
  };
}

window.__wizBack = function() {
  wizardStep = Math.max(1, wizardStep - 1);
  renderWizard();
};

window.__wizRefsNext = function() {
  if (!wizardData.refs.length) {
    toast(t('concepts.refs_required'), 'error');
    return;
  }
  wizardStep = 4;
  renderWizard();
};

function renderWizardStep4(wiz) {
  wiz.innerHTML = '<h4>' + t('concepts.step4') + '</h4>'
    + '<div class="system-status"><strong>' + escapeHtml(wizardData.name) + '</strong> · '
    + escapeHtml(categoryLabel(wizardData.category)) + '<br>'
    + escapeHtml(wizardData.description || t('concepts.no_description')) + '<br>'
    + tn('concepts.examples', wizardData.refs.length) + ' · '
    + t('concepts.mode', { mode: recognitionLevelLabel(wizardData.auto_threshold) }) + '</div>'
    + '<button class="btn" onclick="window.__wizBack()">' + t('concepts.back') + '</button> '
    + '<button class="btn btn-primary" id="wiz-create-final" onclick="window.__wizCreate()">' + t('concepts.teach') + '</button>';
}

window.__wizCreate = async function() {
  var button = document.getElementById('wiz-create-final');
  if (button) button.disabled = true;
  try {
    await createConceptWithReferences({
      name: wizardData.name,
      category: wizardData.category,
      description: wizardData.description,
      search_terms: wizardData.search_terms,
      auto_threshold: wizardData.auto_threshold,
    }, wizardData.refs);
    document.getElementById('concept-wizard').style.display = 'none';
    wizardStep = 0;
    loadConcepts();
  } catch(err) {
    toast(t('common.error', { message: err.message }), 'error');
    if (button) button.disabled = false;
  }
};

// ── Concept list ────────────────────────────────────────────────────────────

async function loadConcepts() {
  var container = document.getElementById('concepts-tab-list');
  try {
    var data = await listConcepts();
    conceptsById = new Map(data.concepts.map(function(concept) { return [concept.id, concept]; }));
    if (!data.concepts.length) {
      container.innerHTML = '<div class="empty-state"><span class="empty-state-icon"><svg class="ico" aria-hidden="true"><use href="#i-sparkle"/></svg></span><p>' + t('concepts.none') + '</p><small>' + t('concepts.none_hint') + '</small></div>';
      return;
    }
    container.innerHTML = data.concepts.map(function(c) {
      return '<div class="detail-panel" style="margin-bottom:8px;" id="conc-panel-' + c.id + '">'
        + '<strong>' + escapeHtml(c.name) + '</strong> <span style="color:var(--text-muted);">(' + escapeHtml(categoryLabel(c.category)) + ')</span>'
        + ' — ' + tn('concepts.recognised', c.assoc_count || 0) + ', ' + tn('concepts.example_count', c.ref_count || 0)
        + '<div style="display:flex;gap:6px;margin-top:6px;flex-wrap:wrap;">'
        + '<button class="btn" onclick="window.__editConcept(' + c.id + ')">' + t('common.edit') + '</button>'
        + '<button class="btn" onclick="window.__autoMatch(' + c.id + ')">' + t('concepts.find_in_photos') + '</button>'
        + '<button class="btn" onclick="window.__viewAssoc(' + c.id + ')">' + t('concepts.recognised_items') + '</button>'
        + '<button class="btn" onclick="window.__viewRefs(' + c.id + ')">' + t('concepts.example_images') + '</button>'
        + '<button class="btn btn-danger" onclick="window.__delConcept(' + c.id + ')">' + t('common.delete') + '</button>'
        + '</div>'
        + '<div id="conc-extras-' + c.id + '" style="margin-top:8px;"></div>'
        + '</div>';
    }).join('');
  } catch (err) {
    container.innerHTML = '<p style="color:var(--accent);">' + escapeHtml(t('common.error', { message: err.message })) + '</p>';
  }
}

// ── Edit concept ────────────────────────────────────────────────────────────

window.__editConcept = function(id) {
  var concept = conceptsById.get(id);
  if (!concept) return;
  var threshold = concept.auto_threshold != null ? concept.auto_threshold : 0.65;
  var el = document.getElementById('conc-extras-' + id);
  el.innerHTML = '<div style="margin-top:8px;padding:8px;background:var(--bg-card);border-radius:4px;">'
    + '<input type="text" id="edit-name-' + id + '" value="' + escapeHtml(concept.name) + '" style="width:100%;margin-bottom:4px;" placeholder="' + t('albums.name') + '">'
    + '<textarea id="edit-desc-' + id + '" rows="2" style="width:100%;margin-bottom:4px;" placeholder="' + t('concepts.description') + '">' + escapeHtml(concept.description || '') + '</textarea>'
    + '<input type="text" id="edit-terms-' + id + '" value="' + escapeHtml(concept.search_terms || '') + '" style="width:100%;margin-bottom:4px;" placeholder="' + t('concepts.search_terms') + '">'
    + '<label>' + t('concepts.precision') + '<select id="edit-thresh-' + id + '">'
    + recognitionLevelOptions(threshold) + '</select></label>'
    + '<div style="margin-top:4px;">'
    + '<button class="btn" onclick="window.__saveConcept(' + id + ')" style="background:var(--accent);color:#fff;">' + t('common.save') + '</button> '
    + '<button class="btn" onclick="document.getElementById(\'conc-extras-' + id + '\').innerHTML=\'\'">' + t('common.cancel') + '</button></div></div>';
};

window.__saveConcept = async function(id) {
  try {
    await updateConcept(id, {
      name: document.getElementById('edit-name-' + id).value,
      description: document.getElementById('edit-desc-' + id).value,
      search_terms: document.getElementById('edit-terms-' + id).value,
      auto_threshold: parseFloat(document.getElementById('edit-thresh-' + id).value),
    });
    document.getElementById('conc-extras-' + id).innerHTML = '';
    loadConcepts();
  } catch(err) { toast(t('common.error', { message: err.message }), 'error'); }
};

// ── Recognition suggestions ────────────────────────────────────────────────

window.__autoMatch = async function(conceptId) {
  var el = document.getElementById('conc-extras-' + conceptId);
  var concept = conceptsById.get(conceptId) || {};
  var threshold = concept.auto_threshold != null ? concept.auto_threshold : 0.65;
  el.innerHTML = '<div class="form-grid compact-form">'
    + '<input type="hidden" id="match-topk-' + conceptId + '" value="80">'
    + '<label>' + t('concepts.precision_short') + '<select id="match-threshold-' + conceptId + '">'
    + recognitionLevelOptions(threshold) + '</select></label>'
    + '</div><button class="btn btn-primary" onclick="window.__runAutoMatch(' + conceptId + ')">' + t('concepts.find_suggestions') + '</button>';
};

window.__runAutoMatch = async function(conceptId) {
  var el = document.getElementById('conc-extras-' + conceptId);
  var topK = parseInt(document.getElementById('match-topk-' + conceptId).value) || 80;
  var threshold = parseFloat(document.getElementById('match-threshold-' + conceptId).value);
  el.innerHTML = '<p style="color:var(--text-muted);">' + t('concepts.searching') + '</p>';
  try {
    var data = await findConceptMatches(conceptId, topK, threshold);
    if (!data.matches.length) {
      el.innerHTML = '<p style="color:var(--text-muted);">' + t('concepts.no_matches') + '</p>';
      return;
    }
    var html = '<p style="font-size:11px;margin-bottom:4px;">' + tn('concepts.suggestions', data.matches.length) + '</p>'
      + '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(120px,1fr));gap:6px;">';
    data.matches.forEach(function(m) {
      var lightboxAttrs = m.media_type === 'image'
        ? ' data-lightbox-src="' + escapeHtml(mediaUrl(m.resolved_path)) + '" data-lightbox-title="' + escapeHtml(m.arquivo || '') + '"'
        : '';
      var thumb = m.thumbnail_url ? '<img src="' + escapeHtml(m.thumbnail_url) + '" loading="lazy"' + lightboxAttrs + ' style="width:100%;aspect-ratio:1;object-fit:cover;border-radius:4px;">' : '<div style="aspect-ratio:1;background:var(--bg-card);border-radius:4px;"><svg class="ico ico-em" aria-hidden="true"><use href="#i-photos"/></svg></div>';
      html += '<div style="font-size:10px;text-align:center;">' + thumb
        + '<div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escapeHtml((m.arquivo || '').slice(0, 20)) + '</div>'
        + '<label style="font-size:9px;"><input type="checkbox" class="match-confirm" data-dbid="' + m.db_id + '" checked> ' + t('concepts.confirm') + '</label>'
        + '</div>';
    });
    html += '</div>'
      + '<button class="btn" style="margin-top:6px;background:var(--accent);color:#fff;" onclick="window.__applyMatches(' + conceptId + ')">' + t('concepts.confirm_selection') + '</button>';
    el.innerHTML = html;
  } catch(err) { el.innerHTML = '<p style="color:var(--accent);">' + escapeHtml(t('common.error', { message: err.message })) + '</p>'; }
};

window.__applyMatches = async function(conceptId) {
  var confirmIds = [];
  var rejectIds = [];
  // Only this concept's: the suggestions of another may be open too.
  document.querySelectorAll('#conc-extras-' + conceptId + ' .match-confirm').forEach(function(cb) {
    var dbId = parseInt(cb.dataset.dbid);
    if (cb.checked) confirmIds.push(dbId);
    else rejectIds.push(dbId);
  });
  try {
    if (confirmIds.length) await confirmConceptMedia(conceptId, confirmIds);
    if (rejectIds.length) await rejectConceptMedia(conceptId, rejectIds);
    toast(tn('concepts.confirmed', confirmIds.length) + ', ' + tn('concepts.discarded', rejectIds.length), 'success');
    document.getElementById('conc-extras-' + conceptId).innerHTML = '';
    loadConcepts();
  } catch(err) { toast(t('common.error', { message: err.message }), 'error'); }
};

// ── View associations ───────────────────────────────────────────────────────

window.__viewAssoc = async function(conceptId, page) {
  page = page || associationPages.get(conceptId) || 1;
  associationPages.set(conceptId, page);
  var el = document.getElementById('conc-extras-' + conceptId);
  el.innerHTML = '<p style="color:var(--text-muted);">' + t('common.loading') + '</p>';
  try {
    var data = await getConceptAssociations(conceptId, page, 30);
    if (page > data.total_pages) {
      // The last page's photos were removed: show the one that is last now.
      return window.__viewAssoc(conceptId, data.total_pages);
    }
    if (!data.total) {
      el.innerHTML = '<p style="color:var(--text-muted);">' + t('concepts.none_recognised') + '</p>';
      return;
    }
    var html = '<p style="font-size:11px;">' + tn('concepts.recognised', data.total) + ' · ' + t('concepts.page', { page: data.page, pages: data.total_pages }) + '</p>'
      + '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(120px,1fr));gap:6px;">';
    data.records.forEach(function(m) {
      var lightboxAttrs = m.media_type === 'image'
        ? ' data-lightbox-src="' + escapeHtml(mediaUrl(m.resolved_path)) + '" data-lightbox-title="' + escapeHtml(m.arquivo || '') + '"'
        : '';
      var thumb = m.thumbnail_url ? '<img src="' + escapeHtml(m.thumbnail_url) + '" loading="lazy"' + lightboxAttrs + ' style="width:100%;aspect-ratio:1;object-fit:cover;border-radius:4px;">' : '<div style="aspect-ratio:1;background:var(--bg-card);border-radius:4px;"><svg class="ico ico-em" aria-hidden="true"><use href="#i-photos"/></svg></div>';
      html += '<div style="font-size:10px;text-align:center;">' + thumb
        + '<div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escapeHtml((m.arquivo || '').slice(0, 20)) + '</div>'
        + '<label style="font-size:9px;"><input type="checkbox" class="assoc-reject" data-dbid="' + m.db_id + '"> ' + t('common.remove') + '</label></div>';
    });
    html += '</div>'
      + '<div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap;">'
      + '<button class="btn" ' + (data.page <= 1 ? 'disabled' : '') + ' onclick="window.__viewAssoc(' + conceptId + ',' + (data.page - 1) + ')">' + t('common.previous') + '</button>'
      + '<button class="btn" ' + (data.page >= data.total_pages ? 'disabled' : '') + ' onclick="window.__viewAssoc(' + conceptId + ',' + (data.page + 1) + ')">' + t('common.next') + '</button>'
      + '<button class="btn btn-danger" onclick="window.__removeAssoc(' + conceptId + ')">' + t('concepts.remove_selected') + '</button></div>';
    el.innerHTML = html;
  } catch(err) { el.innerHTML = '<p style="color:var(--accent);">' + escapeHtml(t('common.error', { message: err.message })) + '</p>'; }
};

window.__removeAssoc = async function(conceptId) {
  var ids = [];
  document.querySelectorAll('#conc-extras-' + conceptId + ' .assoc-reject:checked').forEach(function(cb) { ids.push(parseInt(cb.dataset.dbid)); });
  if (!ids.length) { toast(t('concepts.none_selected'), 'info'); return; }
  try {
    await rejectConceptMedia(conceptId, ids);
    toast(tn('concepts.removed', ids.length), 'success');
    window.__viewAssoc(conceptId);
    loadConcepts();
  } catch(err) { toast(t('common.error', { message: err.message }), 'error'); }
};

// ── View references ─────────────────────────────────────────────────────────

window.__viewRefs = async function(conceptId) {
  var el = document.getElementById('conc-extras-' + conceptId);
  el.innerHTML = '<p style="color:var(--text-muted);">' + t('concepts.loading_examples') + '</p>';
  try {
    var data = await getConceptReferences(conceptId);
    var refs = data.references || [];
    var html = '<p style="font-size:11px;">' + tn('concepts.examples', refs.length) + '</p>';
    if (refs.length) {
      html += '<div style="display:flex;gap:6px;flex-wrap:wrap;">';
      refs.forEach(function(ref) {
        html += '<div style="font-size:10px;text-align:center;">'
          + (ref.thumbnail ? '<img src="data:image/jpeg;base64,' + escapeHtml(ref.thumbnail) + '" style="width:80px;height:80px;object-fit:cover;border-radius:4px;">' : '<div style="width:80px;height:80px;background:var(--bg-card);border-radius:4px;"><svg class="ico ico-em" aria-hidden="true"><use href="#i-photos"/></svg></div>')
          + '<div>' + escapeHtml((ref.label || '').slice(0, 15)) + '</div>'
          + '<button class="btn btn-danger" style="font-size:9px;padding:1px 4px;" onclick="window.__delRef(' + conceptId + ',' + ref.id + ')">X</button></div>';
      });
      html += '</div>';
    }
    html += '<div style="margin-top:6px;">'
      + '<input type="file" id="ref-upload-' + conceptId + '" accept="image/*" multiple style="font-size:11px;"> '
      + '<button class="btn" onclick="window.__addRef(' + conceptId + ')">' + t('common.add') + '</button></div>';
    el.innerHTML = html;
  } catch(err) { el.innerHTML = '<p style="color:var(--accent);">' + escapeHtml(t('common.error', { message: err.message })) + '</p>'; }
};

window.__addRef = async function(conceptId) {
  var fileInput = document.getElementById('ref-upload-' + conceptId);
  if (!fileInput.files.length) return;
  try {
    await addConceptReferences(conceptId, fileInput.files);
    window.__viewRefs(conceptId);
  } catch(err) { toast(t('common.error', { message: err.message }), 'error'); }
};

window.__delRef = async function(conceptId, refId) {
  try {
    await deleteConceptReference(conceptId, refId);
    window.__viewRefs(conceptId);
    loadConcepts();
  } catch(err) { toast(t('common.error', { message: err.message }), 'error'); }
};

window.__delConcept = async function(id) {
  var ok = await confirmModal(t('concepts.forget_confirm'), {
    kicker: t('concepts.kicker'), title: t('concepts.forget_title'), confirmLabel: t('concepts.forget'), danger: true,
  });
  if (!ok) return;
  try {
    await deleteConcept(id);
    toast(t('concepts.forgotten'), 'success');
    loadConcepts();
  } catch(err) { toast(t('common.error', { message: err.message }), 'error'); }
};
