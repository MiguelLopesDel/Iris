"""Model quality regressions: index a synthetic catalogue with the real models and compare.

    python scripts/quality_regression.py                       # the default model
    python scripts/quality_regression.py --model google/siglip2-base-patch16-224
    python scripts/quality_regression.py --update-baseline     # accept the numbers of this run

The catalogue (tests/quality/synthetic_catalog.py) is drawn once into
--workdir and indexed by the real indexer (OCR, captions, the embedding model)
once per model and catalogue version; later runs only search it again. Each
search mode of the gallery is measured, the OCR and the captions against the
words drawn, duplicate grouping against the altered copies, and the quick
search in Portuguese once the annotations are translated (core/annotation_translation).

The numbers are compared with tests/quality/baselines/<model>.json: a metric
that falls by more than one case's worth fails the run (exit 1). Heavy: it
loads the models, so it runs on a developer machine, not in CI.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from _path import ensure_project_root

ensure_project_root()

from core.ai.embedding_models import DEFAULT_MODEL  # noqa: E402
from core.catalog import catalog_changes  # noqa: E402
from core.features.duplicates import find_duplicate_groups  # noqa: E402
from core.search import (  # noqa: E402
    annotation_translation,
    phrase_encoder,
    phrase_index,
    text_index,
)
from core.search.search_engine import IrisEngine, SearchOptions  # noqa: E402
from tests.quality import metrics  # noqa: E402
from tests.quality import synthetic_catalog as catalog  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASELINES = ROOT / "tests" / "quality" / "baselines"
# The gallery's presets (static/gallery.js, gallerySearchOptions) and its threshold.
_PRESETS = {
    catalog.COMPLETE: {"balance": 0.5, "text_bonus": 2.0, "lexical_weight": 0.25},
    catalog.SCENE: {"balance": 1.0, "text_bonus": 0.0, "lexical_weight": 0.0},
    catalog.ANNOTATIONS: {"balance": 0.0, "text_bonus": 0.0, "lexical_weight": 0.0},
}
_THRESHOLD = 0.15
_TOP_K = 10


def _slug(model: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")


def _catalogue(workdir: Path, seed: int) -> tuple[Path, catalog.Manifest]:
    folder = workdir / f"catalog-v{catalog.GENERATOR_VERSION}-s{seed}"
    if not (folder / "manifest.json").exists():
        partial = folder.with_name(folder.name + ".partial")
        if partial.exists():
            shutil.rmtree(partial)
        catalog.build(partial, seed)
        partial.rename(folder)
    return folder, catalog.Manifest.from_json((folder / "manifest.json").read_text(encoding="utf-8"))


def _index(folder: Path, workdir: Path, model: str, device: str) -> Path:
    db = workdir / f"index-{_slug(model)}-{catalog.fingerprint(folder)}.db"
    if db.exists():
        return db
    partial = db.with_suffix(".partial.db")
    for leftover in partial.parent.glob(partial.name + "*"):
        leftover.unlink()
    started = time.perf_counter()
    subprocess.run(
        [sys.executable, "-m", "core.indexing.indexer", "--dir", str(folder), "--db", str(partial), "--model", model,
         "--device", device, "--no-faces", "--whisper-model", "none", "--clap-model", "none"],
        cwd=ROOT, check=True,
    )
    for suffix in ("", "-wal", "-shm"):
        source = Path(str(partial) + suffix)
        if source.exists():
            source.rename(Path(str(db) + suffix))
    print(f"indexed in {time.perf_counter() - started:.0f} s")
    return db


def _translated_copy(db: Path, device: str) -> Path:
    """The index with its annotations translated into Portuguese (cached beside it)."""
    copy = db.with_name(db.stem + "-pt.db")
    if copy.exists():
        return copy
    partial = copy.with_suffix(".partial.db")
    source = sqlite3.connect(db)
    target = sqlite3.connect(partial)
    source.backup(target)
    source.close()
    translator = annotation_translation.Translator(annotation_translation.MARIAN, device)
    with target:
        text_index.ensure(target)
        text_index.enqueue_all(target)
    while annotation_translation.translate_batch(target, translator.translate, "pt"):
        pass
    target.close()
    partial.rename(copy)
    return copy


def _texts(db: Path) -> tuple[dict[str, str], dict[str, str]]:
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT arquivo, texto_extraido, descricao_ia FROM media").fetchall()
    conn.close()
    return {r[0]: r[1] or "" for r in rows}, {r[0]: r[2] or "" for r in rows}


def _names(results) -> list[str]:
    return [result.arquivo for result in results]


def _search(engine: IrisEngine, mode: str, query: str) -> list[str]:
    if mode in (catalog.QUICK, catalog.QUICK_TRANSLATED):
        return _names(engine.search_words(query, SearchOptions(top_k=_TOP_K), text_index.ALL))
    if mode == catalog.WRITTEN:
        return _names(engine.search_words(query, SearchOptions(top_k=_TOP_K), text_index.WRITTEN))
    options = SearchOptions(top_k=_TOP_K, threshold=_THRESHOLD, **_PRESETS[mode])
    return _names(engine.search_text(query, options))


def evaluate(folder: Path, manifest: catalog.Manifest, db: Path, model: str, translated: Path | None,
             device: str, misses: list[str]) -> dict[str, metrics.Metric]:
    """The metrics of a run; what it got wrong goes to ``misses``, one line each."""
    found_text, found_caption = _texts(db)
    out: dict[str, metrics.Metric] = {}
    out.update(metrics.ocr({i.name: i.words for i in manifest.items if i.words}, found_text))
    out.update(metrics.captions({i.name: i.keywords for i in manifest.items if i.keywords}, found_caption))

    engine = IrisEngine(db_path=db, model_name=model, media_root=folder, weights_path=db.with_suffix(".w.json"),
                        load_model=True, device=device)
    with sqlite3.connect(db) as conn:
        text_index.ensure(conn)
    def ranked(mode: str, searched: IrisEngine) -> None:
        results = []
        for query in (q for q in manifest.queries if mode in q.modes):
            returned = _search(searched, mode, query.text)
            results.append((query.expected, returned))
            if not set(query.expected) & set(returned):
                misses.append(f"{mode}: '{query.text}' wanted {query.expected}, got {returned[:3]}")
        out.update(metrics.ranking(mode, results))

    for mode in (catalog.QUICK, catalog.WRITTEN, *catalog.MODEL_MODES):
        ranked(mode, engine)

    groups = find_duplicate_groups(engine, require_existing_files=False)
    copies: dict[str, set[str]] = {}
    for item in manifest.items:
        if item.duplicate_of:
            copies.setdefault(item.duplicate_of, {item.duplicate_of}).add(item.name)
    found_groups = [[m.arquivo for m in g.items] for g in groups]
    # A copy caught at import waits in the review quarantine, out of the
    # catalogue: caught all the same.
    with sqlite3.connect(db) as conn:
        found_groups += [[Path(candidate).name, matched] for candidate, matched in conn.execute(
            "SELECT r.candidate_path, m.arquivo FROM import_review r JOIN media m ON m.id = r.match_meme_id"
        )]
    out.update(metrics.duplicates(copies.values(), found_groups))
    together = metrics._pairs(found_groups)
    for original, names in copies.items():
        apart = sorted(n for n in names - {original} if frozenset((original, n)) not in together)
        if apart:
            misses.append(f"duplicates: {original} not grouped with {apart}")

    # The annotations by meaning, with no search model: what the annotations'
    # mode is asked, and the searches in the language they are translated into.
    encoder = phrase_encoder.PhraseEncoder()
    with sqlite3.connect(db) as conn:
        phrase_index.ensure(conn, phrase_encoder.NAME)
        while phrase_index.index_batch(conn, encoder.encode, annotation_translation.annotation_text):
            pass
    results = []
    for query in manifest.queries:
        if {catalog.ANNOTATIONS, catalog.QUICK_TRANSLATED} & set(query.modes):
            returned = _names(engine.search_phrases(
                query.text, encoder.encode([query.text])[0], SearchOptions(top_k=_TOP_K), phrase_index.ABOUT))
            results.append((query.expected, returned))
            if not set(query.expected) & set(returned):
                misses.append(f"meaning: '{query.text}' wanted {query.expected}, got {returned[:3]}")
    out.update(metrics.ranking("meaning", results))

    if translated is not None:
        engine_pt = IrisEngine(db_path=translated, model_name=model, media_root=folder,
                               weights_path=db.with_suffix(".w.json"), load_model=False)
        with sqlite3.connect(translated) as conn:
            text_index.follow(conn, catalog_changes.current, catalog_changes.since)
        ranked(catalog.QUICK_TRANSLATED, engine_pt)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=os.environ.get("IRIS_MODEL") or DEFAULT_MODEL)
    parser.add_argument("--device", default="auto", choices=("auto", "cuda", "cpu"))
    parser.add_argument("--workdir", type=Path, default=ROOT / "data" / "eval" / "synthetic")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--no-translation", action="store_true", help="skip the translated quick search")
    parser.add_argument("--update-baseline", action="store_true", help="save this run as the baseline")
    args = parser.parse_args()

    if args.device == "cuda":
        import torch

        if not torch.cuda.is_available():
            # The indexer would quietly fall back to the CPU, many times slower.
            print(f"--device cuda, but this Python's torch ({torch.__version__}) sees no GPU")
            return 2
    args.workdir.mkdir(parents=True, exist_ok=True)
    folder, manifest = _catalogue(args.workdir, args.seed)
    db = _index(folder, args.workdir, args.model, args.device)
    device = "cpu" if args.device == "auto" else args.device
    translated = None if args.no_translation else _translated_copy(db, device)
    misses: list[str] = []
    now = evaluate(folder, manifest, db, args.model, translated, args.device, misses)

    report = {
        "model": args.model, "generator_version": catalog.GENERATOR_VERSION, "seed": args.seed,
        "catalog": catalog.fingerprint(folder), "metrics": {k: m.to_json() for k, m in sorted(now.items())},
    }
    for line in misses:
        print("  miss  " + line)
    reports = args.workdir / "reports"
    reports.mkdir(exist_ok=True)
    (reports / f"{_slug(args.model)}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    baseline_path = BASELINES / f"{_slug(args.model)}.json"
    if args.update_baseline:
        BASELINES.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"baseline saved: {baseline_path.relative_to(ROOT)}")
    if not baseline_path.exists():
        for name, metric in sorted(now.items()):
            print(f"  {name:42} {metric.value:6.3f}  (n={metric.n})")
        print(f"no baseline for {args.model}: run with --update-baseline to record one")
        return 0
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    if baseline.get("catalog") != report["catalog"]:
        print("the baseline was measured on another catalogue (generator or seed changed): "
              "run with --update-baseline after checking the numbers")
        return 1
    changes = metrics.compare(now, baseline["metrics"])
    for change in changes:
        mark = "WORSE" if change.worse else "better" if change.better else ""
        print(f"  {change.metric:42} {change.baseline:6.3f} -> {change.now:6.3f}  (n={change.n}) {mark}")
    worse = [c for c in changes if c.worse]
    if worse:
        print(f"{len(worse)} metric(s) regressed")
        return 1
    print("no regression")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
