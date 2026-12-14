"""Build a self-contained HTML visual report from UI validation manifests.

Reads JSON manifests produced by Web (Playwright), Android JVM (Robolectric +
Compose), and Android emulator suites under ``<report_dir>/manifests/*.json``
and writes ``<report_dir>/index.html``.
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def load_manifests(report_dir: Path) -> list[dict[str, Any]]:
    """Read all suite manifests under ``<report_dir>/manifests`` sorted by name."""
    manifests_dir = report_dir / "manifests"
    if not manifests_dir.is_dir():
        return []
    manifests: list[dict[str, Any]] = []
    for path in sorted(manifests_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get("checks"), list):
            manifests.append(payload)
    return manifests


def summarize_checks(checks: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute top-level pass/fail and platform/viewport counts for the report."""
    total = len(checks)
    passed = sum(1 for item in checks if item.get("passed"))
    failed = total - passed
    by_platform = Counter(str(item.get("platform") or "unknown") for item in checks)
    by_category = Counter(str(item.get("category") or "screen") for item in checks)
    screens = sorted({str(item.get("screen") or "") for item in checks if item.get("screen")})
    viewports = sorted({str(item.get("viewport") or "") for item in checks if item.get("viewport")})
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "by_platform": dict(sorted(by_platform.items())),
        "by_category": dict(sorted(by_category.items())),
        "screens": screens,
        "viewports": viewports,
    }


def write_manifest(report_dir: Path, suite: str, checks: list[dict[str, Any]]) -> Path:
    """Persist one suite's validation results in the shared manifest format."""
    manifests_dir = report_dir / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    target = manifests_dir / f"{suite}.json"
    payload = {
        "suite": suite,
        "generated_at": datetime.now(UTC).isoformat(),
        "checks": checks,
    }
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return target


def build_report(report_dir: Path) -> Path:
    """Merge all manifests under ``report_dir`` into ``<report_dir>/index.html``."""
    report_dir.mkdir(parents=True, exist_ok=True)
    manifests = load_manifests(report_dir)
    checks: list[dict[str, Any]] = []
    suites: list[dict[str, Any]] = []
    for manifest in manifests:
        suite_checks = manifest.get("checks", [])
        checks.extend(suite_checks)
        suites.append({
            "suite": manifest.get("suite", "unknown"),
            "generated_at": manifest.get("generated_at", ""),
            "total": len(suite_checks),
            "failed": sum(1 for item in suite_checks if not item.get("passed")),
        })

    summary = summarize_checks(checks)
    data_blob = json.dumps(
        {
            "generated_at": datetime.now(UTC).isoformat(),
            "summary": summary,
            "suites": suites,
            "checks": checks,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    html = _HTML_TEMPLATE.replace("__REPORT_DATA__", data_blob)
    output = report_dir / "index.html"
    output.write_text(html, encoding="utf-8")
    return output


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Iris UI Validation Report</title>
<style>
  :root {
    --bg: #0f1115;
    --panel: #171b22;
    --panel-2: #1e242e;
    --border: #2a3240;
    --text: #e8edf5;
    --muted: #98a4b8;
    --accent: #5fa8ff;
    --pass: #34d399;
    --fail: #f87171;
    --warn: #fbbf24;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  header {
    padding: 20px 24px 16px;
    border-bottom: 1px solid var(--border);
    background: var(--panel);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  h1 { margin: 0; font-size: 20px; letter-spacing: -0.01em; }
  .meta { color: var(--muted); font-size: 12px; }
  main { padding: 20px 24px 48px; max-width: 1600px; margin: 0 auto; }
  .summary-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 12px;
    margin-bottom: 18px;
  }
  .stat {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
  }
  .stat-label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }
  .stat-value { font-size: 24px; font-weight: 700; margin-top: 4px; }
  .stat-value.pass { color: var(--pass); }
  .stat-value.fail { color: var(--fail); }
  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px;
    margin-bottom: 18px;
  }
  select, input[type="search"], button {
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 7px 10px;
    font: inherit;
  }
  input[type="search"] { min-width: 220px; flex: 1; }
  button { cursor: pointer; }
  button.active { border-color: var(--accent); color: var(--accent); }
  .cards {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(310px, 1fr));
    gap: 14px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    cursor: pointer;
    transition: border-color 0.15s ease, transform 0.15s ease;
  }
  .card:hover { border-color: var(--accent); transform: translateY(-1px); }
  .card.failed { border-color: rgba(248, 113, 113, 0.55); }
  .shot-box {
    background: #0a0c10;
    height: 210px;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    border-bottom: 1px solid var(--border);
  }
  .shot-box img {
    max-width: 100%;
    max-height: 100%;
    object-fit: contain;
    display: block;
  }
  .no-shot { color: var(--muted); font-size: 12px; padding: 12px; text-align: center; }
  .card-body { padding: 12px 14px; display: flex; flex-direction: column; gap: 6px; }
  .row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .title { font-weight: 600; font-size: 14px; }
  .badges { display: flex; flex-wrap: wrap; gap: 6px; }
  .badge {
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 999px;
    background: var(--panel-2);
    border: 1px solid var(--border);
    color: var(--muted);
  }
  .badge.pass { color: var(--pass); border-color: rgba(52, 211, 153, 0.35); }
  .badge.fail { color: var(--fail); border-color: rgba(248, 113, 113, 0.45); }
  .badge.platform { color: var(--accent); border-color: rgba(95, 168, 255, 0.35); }
  .inv-mini { font-size: 12px; color: var(--muted); }
  .error-line { font-size: 12px; color: var(--fail); white-space: pre-wrap; word-break: break-word; }
  table.matrix {
    width: 100%;
    border-collapse: collapse;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
  }
  table.matrix th, table.matrix td {
    border: 1px solid var(--border);
    padding: 8px 10px;
    text-align: left;
    vertical-align: top;
  }
  table.matrix th { background: var(--panel-2); font-size: 12px; color: var(--muted); }
  .matrix-cell { display: flex; flex-wrap: wrap; gap: 4px; }
  .pill {
    font-size: 11px;
    padding: 3px 7px;
    border-radius: 6px;
    cursor: pointer;
    border: 1px solid transparent;
  }
  .pill.pass { background: rgba(52, 211, 153, 0.14); color: var(--pass); border-color: rgba(52, 211, 153, 0.3); }
  .pill.fail { background: rgba(248, 113, 113, 0.16); color: var(--fail); border-color: rgba(248, 113, 113, 0.4); }
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(5, 7, 10, 0.82);
    display: none;
    align-items: center;
    justify-content: center;
    padding: 24px;
    z-index: 100;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    max-width: 1180px;
    width: 100%;
    max-height: 92vh;
    overflow: auto;
    padding: 18px 20px;
  }
  .modal-grid {
    display: grid;
    grid-template-columns: minmax(280px, 1.3fr) minmax(260px, 1fr);
    gap: 18px;
    margin-top: 14px;
  }
  @media (max-width: 820px) { .modal-grid { grid-template-columns: 1fr; } }
  .modal-shot {
    background: #0a0c10;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px;
    text-align: center;
  }
  .modal-shot img { max-width: 100%; max-height: 70vh; object-fit: contain; }
  .inv-list, .tr-list { list-style: none; padding: 0; margin: 8px 0 0; display: flex; flex-direction: column; gap: 6px; }
  .inv-list li, .tr-list li {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 7px 10px;
    font-size: 12px;
  }
  .inv-list li.fail { border-color: rgba(248, 113, 113, 0.5); }
  .empty { padding: 36px; text-align: center; color: var(--muted); background: var(--panel); border: 1px solid var(--border); border-radius: 10px; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Iris UI Matrix &amp; State Machine Validation</h1>
    <div class="meta" id="report-meta"></div>
  </div>
  <div class="badges" id="suite-badges"></div>
</header>
<main>
  <section class="summary-grid" id="summary"></section>
  <section class="controls">
    <select id="f-platform"><option value="">All platforms</option></select>
    <select id="f-category">
      <option value="">All categories</option>
      <option value="screen">Screens &amp; layouts</option>
      <option value="state_machine">State machines</option>
    </select>
    <select id="f-screen"><option value="">All screens</option></select>
    <select id="f-viewport"><option value="">All viewports</option></select>
    <select id="f-status">
      <option value="">All statuses</option>
      <option value="failed">Failed only</option>
      <option value="passed">Passed only</option>
    </select>
    <input id="f-query" type="search" placeholder="Filter by id, state, invariant, error...">
    <button id="v-grid" class="active" type="button">Grid</button>
    <button id="v-matrix" type="button">Matrix</button>
  </section>
  <section id="content"></section>
</main>
<div class="modal-backdrop" id="modal">
  <div class="modal" role="dialog" aria-modal="true">
    <div class="row">
      <div class="title" id="m-title"></div>
      <button id="m-close" type="button">Close</button>
    </div>
    <div class="badges" id="m-badges" style="margin-top:8px;"></div>
    <div class="modal-grid">
      <div class="modal-shot" id="m-shot"></div>
      <div>
        <div class="stat-label">Invariants</div>
        <ul class="inv-list" id="m-invariants"></ul>
        <div id="m-transitions-wrap" style="margin-top:14px;display:none;">
          <div class="stat-label">State transitions</div>
          <ul class="tr-list" id="m-transitions"></ul>
        </div>
        <div id="m-error-wrap" style="margin-top:14px;display:none;">
          <div class="stat-label">Error</div>
          <pre class="error-line" id="m-error"></pre>
        </div>
      </div>
    </div>
  </div>
</div>
<script>
const DATA = __REPORT_DATA__;
let viewMode = 'grid';

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[ch]));
}

function populateSelect(el, values) {
  values.forEach((v) => {
    const opt = document.createElement('option');
    opt.value = v;
    opt.textContent = v;
    el.appendChild(opt);
  });
}

function init() {
  document.getElementById('report-meta').textContent =
    `Generated at ${DATA.generated_at} · ${DATA.summary.total} checks across ${DATA.suites.length} suite(s)`;
  document.getElementById('suite-badges').innerHTML = DATA.suites.map((s) =>
    `<span class="badge ${s.failed ? 'fail' : 'pass'}">${esc(s.suite)}: ${s.total - s.failed}/${s.total}</span>`
  ).join('');

  const s = DATA.summary;
  document.getElementById('summary').innerHTML = [
    ['Total checks', s.total, ''],
    ['Passed', s.passed, 'pass'],
    ['Failed', s.failed, s.failed ? 'fail' : 'pass'],
    ['Screens', s.screens.length, ''],
    ['Viewports', s.viewports.length, ''],
    ['State machines', s.by_category.state_machine || 0, ''],
  ].map(([label, value, cls]) =>
    `<div class="stat"><div class="stat-label">${esc(label)}</div><div class="stat-value ${cls}">${esc(value)}</div></div>`
  ).join('');

  populateSelect(document.getElementById('f-platform'), Object.keys(s.by_platform));
  populateSelect(document.getElementById('f-screen'), s.screens);
  populateSelect(document.getElementById('f-viewport'), s.viewports);

  ['f-platform', 'f-category', 'f-screen', 'f-viewport', 'f-status', 'f-query']
    .forEach((id) => document.getElementById(id).addEventListener('input', render));
  document.getElementById('v-grid').addEventListener('click', () => setView('grid'));
  document.getElementById('v-matrix').addEventListener('click', () => setView('matrix'));
  document.getElementById('m-close').addEventListener('click', closeModal);
  document.getElementById('modal').addEventListener('click', (e) => {
    if (e.target.id === 'modal') closeModal();
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });
  render();
}

function setView(mode) {
  viewMode = mode;
  document.getElementById('v-grid').classList.toggle('active', mode === 'grid');
  document.getElementById('v-matrix').classList.toggle('active', mode === 'matrix');
  render();
}

function filtered() {
  const platform = document.getElementById('f-platform').value;
  const category = document.getElementById('f-category').value;
  const screen = document.getElementById('f-screen').value;
  const viewport = document.getElementById('f-viewport').value;
  const status = document.getElementById('f-status').value;
  const q = document.getElementById('f-query').value.trim().toLowerCase();
  return DATA.checks.filter((c) => {
    if (platform && c.platform !== platform) return false;
    if (category && (c.category || 'screen') !== category) return false;
    if (screen && c.screen !== screen) return false;
    if (viewport && c.viewport !== viewport) return false;
    if (status === 'failed' && c.passed) return false;
    if (status === 'passed' && !c.passed) return false;
    if (q) {
      const hay = JSON.stringify([c.id, c.screen, c.state, c.viewport, c.invariants, c.transitions, c.error]).toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function render() {
  const items = filtered();
  const root = document.getElementById('content');
  if (!items.length) {
    root.innerHTML = '<div class="empty">No checks match the active filters.</div>';
    return;
  }
  if (viewMode === 'matrix') {
    renderMatrix(root, items);
    return;
  }
  root.innerHTML = `<div class="cards">${items.map((c, idx) => {
    const invs = c.invariants || [];
    const invOk = invs.filter((i) => i.passed).length;
    const shot = c.screenshot
      ? `<img src="${esc(c.screenshot)}" loading="lazy" alt="${esc(c.id)}">`
      : `<div class="no-shot">${c.category === 'state_machine' ? 'State machine verification (no screenshot)' : 'No screenshot captured'}</div>`;
    return `<article class="card ${c.passed ? '' : 'failed'}" data-idx="${idx}">
      <div class="shot-box">${shot}</div>
      <div class="card-body">
        <div class="row">
          <div class="title">${esc(c.screen)} · ${esc(c.state)}</div>
          <span class="badge ${c.passed ? 'pass' : 'fail'}">${c.passed ? 'PASS' : 'FAIL'}</span>
        </div>
        <div class="badges">
          <span class="badge platform">${esc(c.platform)}</span>
          ${c.viewport ? `<span class="badge">${esc(c.viewport)}</span>` : ''}
          ${c.theme ? `<span class="badge">${esc(c.theme)}</span>` : ''}
          ${c.font_scale && c.font_scale !== 1 ? `<span class="badge">${esc(c.font_scale)}x font</span>` : ''}
        </div>
        <div class="inv-mini">Invariants: ${invOk}/${invs.length}${c.duration_ms ? ` · ${c.duration_ms}ms` : ''}</div>
        ${c.error ? `<div class="error-line">${esc(c.error)}</div>` : ''}
      </div>
    </article>`;
  }).join('')}</div>`;
  root.querySelectorAll('.card').forEach((card) => {
    card.addEventListener('click', () => openModal(items[Number(card.dataset.idx)]));
  });
}

function renderMatrix(root, items) {
  const viewports = [...new Set(items.map((c) => c.viewport || 'state-machine'))];
  const rows = [...new Set(items.map((c) => `${c.platform} :: ${c.screen}`))];
  const lookup = new Map();
  items.forEach((c) => {
    const key = `${c.platform} :: ${c.screen} ||| ${c.viewport || 'state-machine'}`;
    if (!lookup.has(key)) lookup.set(key, []);
    lookup.get(key).push(c);
  });
  let html = '<div style="overflow-x:auto;"><table class="matrix"><thead><tr><th>Platform · Screen</th>';
  viewports.forEach((vp) => { html += `<th>${esc(vp)}</th>`; });
  html += '</tr></thead><tbody>';
  rows.forEach((row) => {
    html += `<tr><td><strong>${esc(row)}</strong></td>`;
    viewports.forEach((vp) => {
      const list = lookup.get(`${row} ||| ${vp}`) || [];
      html += '<td><div class="matrix-cell">';
      list.forEach((c) => {
        const globalIdx = DATA.checks.indexOf(c);
        html += `<span class="pill ${c.passed ? 'pass' : 'fail'}" data-global="${globalIdx}">${esc(c.state)}</span>`;
      });
      html += '</div></td>';
    });
    html += '</tr>';
  });
  html += '</tbody></table></div>';
  root.innerHTML = html;
  root.querySelectorAll('.pill').forEach((pill) => {
    pill.addEventListener('click', () => openModal(DATA.checks[Number(pill.dataset.global)]));
  });
}

function openModal(c) {
  document.getElementById('m-title').textContent = `${c.screen} · ${c.state} (${c.id})`;
  document.getElementById('m-badges').innerHTML = [
    `<span class="badge ${c.passed ? 'pass' : 'fail'}">${c.passed ? 'PASS' : 'FAIL'}</span>`,
    `<span class="badge platform">${esc(c.platform)}</span>`,
    c.viewport ? `<span class="badge">${esc(c.viewport)}</span>` : '',
    c.theme ? `<span class="badge">${esc(c.theme)}</span>` : '',
    c.font_scale ? `<span class="badge">font ${esc(c.font_scale)}x</span>` : '',
  ].join('');
  document.getElementById('m-shot').innerHTML = c.screenshot
    ? `<img src="${esc(c.screenshot)}" alt="${esc(c.id)}">`
    : '<div class="no-shot">No screenshot for this check.</div>';
  const invs = c.invariants || [];
  document.getElementById('m-invariants').innerHTML = invs.length
    ? invs.map((i) => `<li class="${i.passed ? 'pass' : 'fail'}"><strong>${i.passed ? '✓' : '✗'} ${esc(i.name)}</strong><br><span class="meta">${esc(i.detail)}</span></li>`).join('')
    : '<li>No individual invariants recorded.</li>';
  const trs = c.transitions || [];
  const trWrap = document.getElementById('m-transitions-wrap');
  trWrap.style.display = trs.length ? '' : 'none';
  document.getElementById('m-transitions').innerHTML = trs.map((t) => `<li>${esc(t)}</li>`).join('');
  const errWrap = document.getElementById('m-error-wrap');
  errWrap.style.display = c.error ? '' : 'none';
  document.getElementById('m-error').textContent = c.error || '';
  document.getElementById('modal').classList.add('open');
}

function closeModal() {
  document.getElementById('modal').classList.remove('open');
}

init();
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    report_dir = Path(args[0]) if args else Path(".iris-ui-report")
    output = build_report(report_dir)
    print(f"UI validation report written to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
